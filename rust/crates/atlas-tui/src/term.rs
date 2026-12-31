//! Terminal plumbing, stdlib only: termios raw mode + winsize + poll +
//! localtime via libc FFI (no crates), ANSI helpers, key/mouse parsing,
//! and a line-diff screen buffer so a redraw emits only changed lines
//! (minimal output — the Python/Textual path repaints widgets).

use std::io::{self, Write};

// ------------------------------------------------------------------ FFI
#[repr(C)]
struct PollFd {
    fd: i32,
    events: i16,
    revents: i16,
}

extern "C" {
    fn tcgetattr(fd: i32, termios: *mut u8) -> i32;
    fn tcsetattr(fd: i32, action: i32, termios: *const u8) -> i32;
    fn ioctl(fd: i32, request: u64, ...) -> i32;
    fn isatty(fd: i32) -> i32;
    fn poll(fds: *mut PollFd, nfds: u64, timeout_ms: i32) -> i32;
    fn localtime_r(timep: *const i64, result: *mut u8) -> *mut u8;
}

const TCSANOW: i32 = 0;
#[cfg(target_os = "linux")]
const TIOCGWINSZ: u64 = 0x5413;
#[cfg(target_os = "macos")]
const TIOCGWINSZ: u64 = 0x40087468;
#[cfg(not(any(target_os = "linux", target_os = "macos")))]
const TIOCGWINSZ: u64 = 0x5413;

pub fn stdin_is_tty() -> bool {
    unsafe { isatty(0) == 1 && isatty(1) == 1 }
}

pub fn winsize() -> (usize, usize) {
    #[repr(C)]
    #[derive(Default)]
    struct WinSize {
        row: u16,
        col: u16,
        x: u16,
        y: u16,
    }
    let mut ws = WinSize::default();
    let rc = unsafe { ioctl(1, TIOCGWINSZ, &mut ws as *mut WinSize) };
    if rc == 0 && ws.col > 0 && ws.row > 0 {
        (ws.col as usize, ws.row as usize)
    } else {
        let cols = std::env::var("COLUMNS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(80);
        let rows = std::env::var("LINES")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(24);
        (cols, rows)
    }
}

/// Wait up to `ms` for stdin to become readable.
pub fn poll_stdin(ms: i32) -> bool {
    let mut pfd = PollFd {
        fd: 0,
        events: 1,
        revents: 0,
    };
    unsafe { poll(&mut pfd, 1, ms) > 0 && pfd.revents & 1 != 0 }
}

/// Local HH:MM (and HH:MM:SS) for a unix timestamp, via localtime_r.
pub fn local_hm(ts: i64) -> String {
    let (h, m, _) = local_hms(ts);
    format!("{h:02}:{m:02}")
}
pub fn local_hms_str(ts: i64) -> String {
    let (h, m, s) = local_hms(ts);
    format!("{h:02}:{m:02}:{s:02}")
}
fn local_hms(ts: i64) -> (i32, i32, i32) {
    // struct tm: 9 ints (sec,min,hour,...) then longs/pointers; 64B is ample.
    let mut tm = [0u8; 64];
    let rc = unsafe { localtime_r(&ts, tm.as_mut_ptr()) };
    if rc.is_null() {
        let secs = ts.rem_euclid(86400);
        return (
            (secs / 3600) as i32,
            ((secs % 3600) / 60) as i32,
            (secs % 60) as i32,
        );
    }
    let get = |off: usize| i32::from_ne_bytes(tm[off..off + 4].try_into().unwrap());
    (get(8), get(4), get(0))
}
pub fn now_hm() -> String {
    let ts = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    local_hm(ts)
}

// ------------------------------------------------------------- raw mode
pub struct RawTerm {
    saved: [u8; 128],
    active: bool,
}

impl RawTerm {
    pub fn enter() -> io::Result<RawTerm> {
        let mut saved = [0u8; 128];
        if unsafe { tcgetattr(0, saved.as_mut_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        let mut raw = saved;
        // glibc/BSD termios head: c_iflag, c_oflag, c_cflag, c_lflag (u32
        // each; macOS tcflag_t is u64 — flags live in the low word either
        // way for the bits we clear), then c_line, c_cc[].
        let flag =
            |buf: &[u8; 128], off: usize| u32::from_ne_bytes(buf[off..off + 4].try_into().unwrap());
        let set = |buf: &mut [u8; 128], off: usize, v: u32| {
            buf[off..off + 4].copy_from_slice(&v.to_ne_bytes())
        };
        // iflag: clear BRKINT(0x2) ICRNL(0x100) INPCK(0x10) ISTRIP(0x20) IXON(0x400)
        let v = flag(&raw, 0) & !(0x2 | 0x100 | 0x10 | 0x20 | 0x400);
        set(&mut raw, 0, v);
        // oflag: clear OPOST(0x1)
        let v = flag(&raw, 4) & !0x1;
        set(&mut raw, 4, v);
        // lflag: clear ECHO(0x8) ICANON(0x2) IEXTEN(0x8000 linux / 0x400 mac) ISIG(0x1)
        let v = flag(&raw, 12) & !(0x8 | 0x2 | 0x8000 | 0x400 | 0x1);
        set(&mut raw, 12, v);
        // c_cc: VMIN=6, VTIME=5 (linux); macOS VMIN=16, VTIME=17. Setting
        // both pairs is harmless (those slots are VEOL/VEOF-ish extras we
        // do not rely on in raw mode). c_cc starts at byte 17 on linux
        // (after c_line) and byte 32+1 on macOS (u64 flags + c_cc[20] at
        // 32, no c_line). Detect via flag word size is overkill: this
        // binary targets linux first; macOS gets poll()-driven reads with
        // VMIN left at its default 1, which still works because we only
        // read after poll() says readable.
        #[cfg(target_os = "linux")]
        {
            raw[17 + 6] = 0; // VMIN
            raw[17 + 5] = 0; // VTIME
        }
        if unsafe { tcsetattr(0, TCSANOW, raw.as_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        let mut out = io::stdout().lock();
        // alt screen, mouse (1000+1006 SGR), bracketed paste off, hide cursor
        let _ = out.write_all(b"\x1b[?1049h\x1b[?1000h\x1b[?1006h\x1b[?25l\x1b[2J");
        let _ = out.flush();
        Ok(RawTerm {
            saved,
            active: true,
        })
    }

    /// Hand the terminal back (native harness launch / exit).
    pub fn suspend(&mut self) {
        if !self.active {
            return;
        }
        let mut out = io::stdout().lock();
        let _ = out.write_all(b"\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l");
        let _ = out.flush();
        unsafe { tcsetattr(0, TCSANOW, self.saved.as_ptr()) };
        self.active = false;
    }

    pub fn resume(&mut self) -> io::Result<()> {
        // Re-derive raw from the saved settings (same transform as enter,
        // minus re-saving: `saved` must stay the user's original).
        let keep = self.saved;
        let fresh = RawTerm::enter()?;
        self.saved = keep;
        self.active = fresh.active;
        std::mem::forget(fresh);
        Ok(())
    }
}

impl Drop for RawTerm {
    fn drop(&mut self) {
        self.suspend();
    }
}

// ----------------------------------------------------------------- ANSI
pub fn fg(hex: &str) -> String {
    let (r, g, b) = hex_rgb(hex);
    format!("\x1b[38;2;{r};{g};{b}m")
}
pub fn bg(hex: &str) -> String {
    let (r, g, b) = hex_rgb(hex);
    format!("\x1b[48;2;{r};{g};{b}m")
}
fn hex_rgb(hex: &str) -> (u8, u8, u8) {
    let h = hex.trim_start_matches('#');
    let p = |i: usize| u8::from_str_radix(h.get(i..i + 2).unwrap_or("0"), 16).unwrap_or(0);
    if h.len() >= 6 {
        (p(0), p(2), p(4))
    } else {
        (232, 227, 218)
    }
}
pub const RESET: &str = "\x1b[0m";
pub const BOLD: &str = "\x1b[1m";
pub const ITALIC: &str = "\x1b[3m";

pub fn paint(text: &str, colour: &str) -> String {
    format!("{}{}{}", fg(colour), text, RESET)
}
pub fn paint_bold(text: &str, colour: &str) -> String {
    format!("{}{}{}{}", BOLD, fg(colour), text, RESET)
}

/// Consume the rest of an escape sequence (after ESC) from `chars`,
/// returning it. CSI: [ params intermediates final(0x40-0x7e).
fn consume_escape<I: Iterator<Item = char>>(chars: &mut I) -> String {
    let mut seq = String::new();
    if let Some(c) = chars.next() {
        seq.push(c);
        if c == '[' {
            for c2 in chars.by_ref() {
                seq.push(c2);
                if ('\x40'..='\x7e').contains(&c2) {
                    break;
                }
            }
        }
    }
    seq
}

/// Visible width: chars outside ANSI escapes (glyphs we use are width 1;
/// emoji in agent text may be width 2 in some terminals — accepted
/// approximation, same class of wart as any hand-rolled renderer).
pub fn visible_width(s: &str) -> usize {
    let mut w = 0;
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        if c == '\x1b' {
            consume_escape(&mut chars);
        } else if c != '\t' {
            w += 1;
        } else {
            w += 4;
        }
    }
    w
}

pub fn strip_ansi(s: &str) -> String {
    let mut out = String::new();
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        if c == '\x1b' {
            consume_escape(&mut chars);
        } else {
            out.push(c);
        }
    }
    out
}

/// Truncate (visible) to `width`, preserving escapes, appending reset.
pub fn truncate(s: &str, width: usize) -> String {
    if visible_width(s) <= width {
        return s.to_string();
    }
    let mut out = String::new();
    let mut w = 0;
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\x1b' {
            out.push(c);
            out.push_str(&consume_escape(&mut chars));
            continue;
        }
        if w >= width {
            break;
        }
        out.push(c);
        w += 1;
    }
    out.push_str(RESET);
    out
}

pub fn pad(s: &str, width: usize) -> String {
    let w = visible_width(s);
    if w >= width {
        truncate(s, width)
    } else {
        format!("{}{}", s, " ".repeat(width - w))
    }
}

/// Word-wrap one (possibly ANSI-coloured) line to `width` visible cols.
/// ANSI sequences travel with the following word; active SGR state is
/// re-applied at each continuation line.
pub fn wrap_line(s: &str, width: usize) -> Vec<String> {
    if width == 0 {
        return vec![String::new()];
    }
    if visible_width(s) <= width {
        return vec![s.to_string()];
    }
    // Tokenise into words; each word keeps its escape sequences.
    let mut words: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\x1b' {
            cur.push(c);
            cur.push_str(&consume_escape(&mut chars));
        } else if c == ' ' {
            if !cur.is_empty() {
                words.push(std::mem::take(&mut cur));
            }
        } else {
            cur.push(c);
        }
    }
    if !cur.is_empty() {
        words.push(cur);
    }
    let mut lines: Vec<String> = Vec::new();
    let mut line = String::new();
    let mut line_w = 0usize;
    let mut active_sgr = String::new();
    for word in words {
        let ww = visible_width(&word);
        if ww > width {
            // hard-split an over-long word
            if line_w > 0 {
                lines.push(std::mem::take(&mut line));
            }
            let mut rest = word.as_str();
            while visible_width(rest) > width {
                let head = truncate(rest, width);
                lines.push(head);
                // advance past `width` visible chars
                let mut seen = 0;
                let mut idx = 0;
                let mut it = rest.char_indices().peekable();
                while let Some((i, c)) = it.next() {
                    if c == '\x1b' {
                        let mut rest_chars = it.by_ref().map(|(_, c2)| c2);
                        consume_escape(&mut rest_chars);
                        continue;
                    }
                    if seen == width {
                        idx = i;
                        break;
                    }
                    seen += 1;
                    idx = rest.len();
                }
                rest = &rest[idx..];
            }
            line = format!("{active_sgr}{rest}");
            line_w = visible_width(rest);
            active_sgr = sgr_state(&line);
            continue;
        }
        let need = if line_w == 0 { ww } else { ww + 1 };
        if line_w + need > width {
            lines.push(std::mem::take(&mut line));
            line = format!("{active_sgr}{word}");
            line_w = ww;
        } else {
            if line_w > 0 {
                line.push(' ');
                line_w += 1;
            }
            line.push_str(&word);
            line_w += ww;
        }
        active_sgr = sgr_state(&line);
    }
    if !line.is_empty() || lines.is_empty() {
        lines.push(line);
    }
    lines
}

fn sgr_state(s: &str) -> String {
    // Last non-reset SGR sequence(s) since the last reset, crudely.
    let mut state = String::new();
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        if c == '\x1b' {
            let mut seq = String::from("\x1b");
            seq.push_str(&consume_escape(&mut chars));
            if seq == "\x1b[0m" || seq == "\x1b[m" {
                state.clear();
            } else if seq.ends_with('m') {
                state.push_str(&seq);
            }
        }
    }
    state
}

pub fn wrap_text(s: &str, width: usize) -> Vec<String> {
    let mut out = Vec::new();
    for line in s.split('\n') {
        out.extend(wrap_line(line, width));
    }
    out
}

// ---------------------------------------------------------- screen diff
/// Previous frame lines; `emit` writes only changed lines (cursor
/// addressed), so an idle tick costs zero bytes and a spinner tick
/// costs one line. This is the "minimal output" requirement.
#[derive(Default)]
pub struct Screen {
    prev: Vec<String>,
    prev_cursor: Option<(usize, usize)>,
    pub last_bytes: usize,
}

impl Screen {
    pub fn new() -> Screen {
        Screen::default()
    }
    pub fn invalidate(&mut self) {
        self.prev.clear();
        self.prev_cursor = None;
    }
    /// Build the escape stream for `lines` (exactly `height` rows).
    /// Returns "" when nothing changed.
    pub fn diff(&mut self, lines: &[String], cursor: Option<(usize, usize)>) -> String {
        let mut out = String::new();
        let full = self.prev.len() != lines.len();
        for (i, line) in lines.iter().enumerate() {
            if full || self.prev.get(i) != Some(line) {
                out.push_str(&format!("\x1b[{};1H{}\x1b[K", i + 1, line));
            }
        }
        if !out.is_empty() || cursor != self.prev_cursor {
            match cursor {
                Some((x, y)) => out.push_str(&format!("\x1b[{};{}H\x1b[?25h", y + 1, x + 1)),
                None => out.push_str("\x1b[?25l"),
            }
        }
        self.prev_cursor = cursor;
        self.prev = lines.to_vec();
        self.last_bytes = out.len();
        out
    }
    pub fn flush(&mut self, lines: &[String], cursor: Option<(usize, usize)>) {
        let bytes = self.diff(lines, cursor);
        if !bytes.is_empty() {
            let mut out = io::stdout().lock();
            let _ = out.write_all(bytes.as_bytes());
            let _ = out.flush();
        }
    }
}

// ------------------------------------------------------------ key input
#[derive(Clone, Debug, PartialEq)]
pub enum Key {
    Char(char),
    Enter,
    Esc,
    Backspace,
    Delete,
    Up,
    Down,
    Left,
    Right,
    Home,
    End,
    Tab,
    BackTab,
    PageUp,
    PageDown,
    Ctrl(char),
    Mouse {
        x: usize,
        y: usize,
        button: u32,
        press: bool,
    },
    Unknown,
}

/// Incremental byte-stream parser. A lone ESC is held until `flush_esc`
/// (caller waits ~30ms) so arrow sequences are not read as Esc+garbage.
#[derive(Default)]
pub struct KeyParser {
    buf: Vec<u8>,
}

impl KeyParser {
    pub fn new() -> KeyParser {
        KeyParser::default()
    }
    pub fn pending_esc(&self) -> bool {
        self.buf == [0x1b]
    }
    pub fn flush_esc(&mut self) -> Vec<Key> {
        if self.pending_esc() {
            self.buf.clear();
            vec![Key::Esc]
        } else {
            Vec::new()
        }
    }
    pub fn feed(&mut self, bytes: &[u8]) -> Vec<Key> {
        self.buf.extend_from_slice(bytes);
        let mut keys = Vec::new();
        loop {
            if self.buf.is_empty() {
                break;
            }
            match self.parse_one() {
                Some((key, consumed)) => {
                    self.buf.drain(..consumed);
                    keys.push(key);
                }
                None => break, // incomplete sequence, wait for more
            }
        }
        keys
    }

    fn parse_one(&self) -> Option<(Key, usize)> {
        let b = &self.buf;
        match b[0] {
            0x1b => self.parse_escape(),
            b'\r' | b'\n' => Some((Key::Enter, 1)), // CR and LF (ctrl+j) both Enter
            0x7f | 0x08 => Some((Key::Backspace, 1)),
            b'\t' => Some((Key::Tab, 1)),
            0x01..=0x1a => Some((Key::Ctrl((b[0] - 1 + b'a') as char), 1)),
            0x00 => Some((Key::Unknown, 1)),
            _ => {
                let txt = std::str::from_utf8(b).ok().or_else(|| {
                    // incomplete UTF-8 at buffer end: wait
                    match std::str::from_utf8(b) {
                        Err(e) if e.error_len().is_none() => None,
                        _ => Some(""),
                    }
                });
                match txt {
                    Some(t) if !t.is_empty() => {
                        let c = t.chars().next().unwrap();
                        Some((Key::Char(c), c.len_utf8()))
                    }
                    Some(_) => Some((Key::Unknown, 1)),
                    None => {
                        if b.len() >= 4 {
                            Some((Key::Unknown, 1))
                        } else {
                            None
                        }
                    }
                }
            }
        }
    }

    fn parse_escape(&self) -> Option<(Key, usize)> {
        let b = &self.buf;
        if b.len() < 2 {
            return None; // maybe lone Esc; caller flushes after timeout
        }
        match b[1] {
            b'[' => {
                // CSI: params/intermediates until final byte 0x40..=0x7e
                let mut i = 2;
                while i < b.len() && !(0x40..=0x7e).contains(&b[i]) {
                    i += 1;
                }
                if i >= b.len() {
                    return if b.len() > 32 {
                        Some((Key::Unknown, b.len()))
                    } else {
                        None
                    };
                }
                let params = std::str::from_utf8(&b[2..i]).unwrap_or("");
                let final_b = b[i];
                let consumed = i + 1;
                if let Some(rest) = params.strip_prefix('<') {
                    // SGR mouse: ESC[<b;x;yM/m
                    let parts: Vec<u32> = rest.split(';').map(|p| p.parse().unwrap_or(0)).collect();
                    if parts.len() == 3 {
                        return Some((
                            Key::Mouse {
                                button: parts[0],
                                x: parts[1].saturating_sub(1) as usize,
                                y: parts[2].saturating_sub(1) as usize,
                                press: final_b == b'M',
                            },
                            consumed,
                        ));
                    }
                    return Some((Key::Unknown, consumed));
                }
                let key = match final_b {
                    b'A' => Key::Up,
                    b'B' => Key::Down,
                    b'C' => Key::Right,
                    b'D' => Key::Left,
                    b'H' => Key::Home,
                    b'F' => Key::End,
                    b'Z' => Key::BackTab,
                    b'~' => match params.split(';').next().unwrap_or("") {
                        "1" | "7" => Key::Home,
                        "4" | "8" => Key::End,
                        "3" => Key::Delete,
                        "5" => Key::PageUp,
                        "6" => Key::PageDown,
                        _ => Key::Unknown,
                    },
                    _ => Key::Unknown,
                };
                Some((key, consumed))
            }
            b'O' => {
                if b.len() < 3 {
                    return None;
                }
                let key = match b[2] {
                    b'A' => Key::Up,
                    b'B' => Key::Down,
                    b'C' => Key::Right,
                    b'D' => Key::Left,
                    b'H' => Key::Home,
                    b'F' => Key::End,
                    _ => Key::Unknown,
                };
                Some((key, 3))
            }
            0x1b => Some((Key::Esc, 1)),
            _ => Some((Key::Esc, 1)), // Alt+key: treat as Esc, key re-parsed next
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_arrows_enter_mouse() {
        let mut p = KeyParser::new();
        assert_eq!(
            p.feed(b"\x1b[A\x1b[B\x1b[C\x1b[D"),
            vec![Key::Up, Key::Down, Key::Right, Key::Left]
        );
        // shift+arrows, SS3, LF enter (ctrl+j from iPad clients)
        assert_eq!(
            p.feed(b"\x1b[1;2A\x1bOA\n\r"),
            vec![Key::Up, Key::Up, Key::Enter, Key::Enter]
        );
        assert_eq!(
            p.feed(b"\x1b[<0;10;5M"),
            vec![Key::Mouse {
                x: 9,
                y: 4,
                button: 0,
                press: true
            }]
        );
        assert_eq!(
            p.feed(b"\x1b[<65;3;4M"),
            vec![Key::Mouse {
                x: 2,
                y: 3,
                button: 65,
                press: true
            }]
        );
        // split sequence across reads
        assert!(p.feed(b"\x1b[").is_empty());
        assert_eq!(p.feed(b"B"), vec![Key::Down]);
        // lone esc held, then flushed
        assert!(p.feed(b"\x1b").is_empty());
        assert!(p.pending_esc());
        assert_eq!(p.flush_esc(), vec![Key::Esc]);
        assert_eq!(
            p.feed("é\x7f".as_bytes()),
            vec![Key::Char('é'), Key::Backspace]
        );
    }

    #[test]
    fn diff_is_minimal() {
        let mut s = Screen::new();
        let frame = vec!["one".to_string(), "two".to_string()];
        assert!(!s.diff(&frame, None).is_empty());
        assert_eq!(s.diff(&frame, None), ""); // idle tick: zero bytes
        let frame2 = vec!["one".to_string(), "TWO".to_string()];
        let d = s.diff(&frame2, None);
        assert!(d.contains("TWO") && !d.contains("one"));
    }

    #[test]
    fn wrap_and_width() {
        assert_eq!(visible_width("\x1b[1mhi\x1b[0m"), 2);
        let lines = wrap_line("the quick brown fox jumps", 10);
        assert!(lines.iter().all(|l| visible_width(l) <= 10));
        assert_eq!(strip_ansi(&lines.join(" ")), "the quick brown fox jumps");
        let coloured = wrap_line(&format!("{}hello world again{}", fg("#e07b39"), RESET), 11);
        assert!(coloured.iter().all(|l| visible_width(l) <= 11));
    }
}
