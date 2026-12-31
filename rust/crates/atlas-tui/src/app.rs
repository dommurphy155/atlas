//! Atlas TUI state machine + frame rendering — Rust port of tui/app.py
//! (Textual). Same panes, grouping, theme, arrow/Enter navigation,
//! native-harness launcher, full-screen Multi-Chat room. Data comes
//! from the Python bridge (tui/bridge.py) which reuses the exact
//! LocalBackend/AtlasClient, so local/remote semantics cannot drift.

use crate::json::{obj, s, Value};
use crate::room;
use crate::term::{
    bg, fg, local_hms_str, now_hm, pad, paint, paint_bold, truncate, visible_width, wrap_text, Key,
    BOLD, RESET,
};

pub const HARNESSES: [&str; 3] = ["claude", "codex", "hermes"];
pub const HARNESS_LABEL: [&str; 3] = ["Claude", "Codex", "Hermes"];
pub const NAV: &[(&str, &[(&str, &str)])] = &[
    ("INFRASTRUCTURE", &[("overview", "Overview")]),
    ("WORKSPACE", &[("chat", "Chat"), ("room", "Multi-Chat")]),
    (
        "CONFIGURATION",
        &[
            ("providers", "Providers & Routing"),
            ("settings", "System Settings"),
        ],
    ),
    ("OBSERVABILITY", &[("monitoring", "Monitoring")]),
    ("ACCOUNT", &[("security", "Security & Account")]),
];
pub const PANE_ORDER: [&str; 7] = [
    "overview",
    "chat",
    "room",
    "providers",
    "settings",
    "monitoring",
    "security",
];

const BG: &str = "#050303";
const PANEL: &str = "#0d0906";
const BORDER: &str = "#2a1c11";
const TEXT: &str = "#e8e3da";
const DIM: &str = "#8a7f72";
const ACCENT: &str = "#e07b39";
const ACCENT2: &str = "#f0a35e";

#[derive(Clone, Debug, PartialEq)]
pub enum Effect {
    Call {
        tag: String,
        method: String,
        args: Value,
    },
    Quit,
}

fn call(tag: &str, method: &str, args: Value) -> Effect {
    Effect::Call {
        tag: tag.into(),
        method: method.into(),
        args,
    }
}

#[derive(Clone, Debug)]
pub enum HitAction {
    Nav(String),
    Harness(usize),
    ChatNew,
    ChatResume,
    Refresh,
    Approval(String),
    RoomItem(usize),
    Focus(String),
    LoginBtn,
}

#[derive(Clone, Debug)]
pub struct Hit {
    pub x: usize,
    pub y: usize,
    pub w: usize,
    pub h: usize,
    pub action: HitAction,
}

pub struct Frame {
    pub lines: Vec<String>,
    pub hits: Vec<Hit>,
    pub cursor: Option<(usize, usize)>,
}

pub struct App {
    pub logged_in: bool,
    pub loading: bool,
    pub username: String,
    pub pane: String,
    pub focus: String,
    pub nav_idx: usize,
    pub harness: usize,
    pub chat_status: String,
    pub side_status: String,
    pub overview: Value,
    pub usage: Value,
    pub live: Value,
    pub logs: Value,
    pub rooms: Vec<Value>,
    pub room_list_idx: usize,
    pub room_id: Option<String>,
    pub room_items: Vec<Value>,
    pub room_detail: Value,
    pub room_tasks: Value,
    pub pending_approval: Option<Value>,
    approval_focused: bool,
    pub queue: Vec<String>,
    pub history: Vec<String>,
    hist_idx: Option<usize>,
    pub expanded: bool,
    cleared_seq: f64,
    pub tick: u64,
    pub input: String,
    pub input_cursor: usize, // byte index
    pub completion_idx: usize,
    pub show_rooms: bool,
    pub show_board: bool,
    pub room_scroll: usize, // lines from bottom
    pub scroll: std::collections::HashMap<String, usize>,
    pub mon_cursor: usize,
    pub mon_log_scroll: usize,
    pub login_user: String,
    pub login_pass: String,
    pub login_error: String,
    pub pending_launch: Option<String>,
}

impl Default for App {
    fn default() -> Self {
        App {
            logged_in: false,
            loading: true,
            username: String::new(),
            pane: "overview".into(),
            focus: "nav".into(),
            nav_idx: 0,
            harness: 0,
            chat_status: String::new(),
            side_status: String::new(),
            overview: Value::Null,
            usage: Value::Null,
            live: Value::Null,
            logs: Value::Null,
            rooms: Vec::new(),
            room_list_idx: 0,
            room_id: None,
            room_items: Vec::new(),
            room_detail: Value::Null,
            room_tasks: Value::Null,
            pending_approval: None,
            approval_focused: false,
            queue: Vec::new(),
            history: Vec::new(),
            hist_idx: None,
            expanded: false,
            cleared_seq: 0.0,
            tick: 0,
            input: String::new(),
            input_cursor: 0,
            completion_idx: 0,
            show_rooms: false,
            show_board: false,
            room_scroll: 0,
            scroll: std::collections::HashMap::new(),
            mon_cursor: 0,
            mon_log_scroll: 0,
            login_user: String::new(),
            login_pass: String::new(),
            login_error: String::new(),
            pending_launch: None,
        }
    }
}

pub fn bar(value: f64, peak: f64, width: usize) -> String {
    if peak <= 0.0 {
        return "-".repeat(width);
    }
    let filled = ((width as f64 * value / peak).round() as i64).clamp(0, width as i64) as usize;
    format!("{}{}", "#".repeat(filled), "-".repeat(width - filled))
}

impl App {
    pub fn pane_focus(pane: &str) -> &'static str {
        match pane {
            "overview" => "overview",
            "chat" => "chat-new",
            "room" => "room-input",
            "providers" => "providers",
            "settings" => "settings",
            "monitoring" => "mon-table",
            "security" => "security",
            _ => "nav",
        }
    }

    pub fn refresh_effects(&self) -> Vec<Effect> {
        if !self.logged_in {
            return Vec::new();
        }
        match self.pane.as_str() {
            "overview" | "providers" | "settings" | "security" => {
                vec![call("overview", "overview_full", obj(vec![]))]
            }
            "monitoring" => vec![call("monitoring", "monitoring", obj(vec![]))],
            "chat" => Vec::new(),
            "room" => {
                let mut v = vec![
                    call("overview", "overview_full", obj(vec![])),
                    call("rooms", "rooms", obj(vec![])),
                ];
                if let Some(id) = &self.room_id {
                    v.push(call(
                        "room_load",
                        "room_load",
                        obj(vec![("room_id", s(id))]),
                    ));
                }
                v
            }
            _ => Vec::new(),
        }
    }

    fn room_load_effect(&self) -> Vec<Effect> {
        match &self.room_id {
            Some(id) => vec![call(
                "room_load",
                "room_load",
                obj(vec![("room_id", s(id))]),
            )],
            None => Vec::new(),
        }
    }

    pub fn go(&mut self, pane: &str) -> Vec<Effect> {
        if !self.logged_in {
            return Vec::new();
        }
        self.pane = pane.to_string();
        if let Some(i) = PANE_ORDER.iter().position(|p| *p == pane) {
            self.nav_idx = i;
        }
        self.focus = Self::pane_focus(pane).to_string();
        self.refresh_effects()
    }

    fn open_pane(&mut self, pane: &str) -> Vec<Effect> {
        self.go(pane)
    }

    fn exit_room(&mut self) -> Vec<Effect> {
        if self.show_rooms || self.show_board {
            self.show_rooms = false;
            self.show_board = false;
            self.focus = "room-input".into();
            return Vec::new();
        }
        self.pane = "overview".into();
        self.nav_idx = 2; // Multi-Chat stays highlighted, like Python
        self.focus = "nav".into();
        self.refresh_effects()
    }

    fn back_to_sidebar(&mut self) {
        self.focus = "nav".into();
    }

    pub fn tick(&mut self) -> Vec<Effect> {
        self.tick += 1;
        if self.tick % 8 == 0 && self.logged_in && self.pane == "room" && self.room_id.is_some() {
            return self.room_load_effect();
        }
        Vec::new()
    }

    // ------------------------------------------------------------ input
    fn input_active(&self) -> bool {
        matches!(
            self.focus.as_str(),
            "room-input" | "login-user" | "login-pass"
        )
    }

    fn edit_target(&mut self) -> Option<(&mut String, &mut usize)> {
        // login fields share the room cursor slot is wrong; give them
        // end-of-text editing (cursor tracked only for room composer,
        // login cursor renders at end). Room is the real composer.
        match self.focus.as_str() {
            "room-input" => Some((&mut self.input, &mut self.input_cursor)),
            _ => None,
        }
    }

    pub fn handle_key(&mut self, key: Key) -> Vec<Effect> {
        match key {
            Key::Mouse { .. } => return Vec::new(), // main routes mouse with hit regions
            Key::Ctrl('c') => return vec![Effect::Quit],
            _ => {}
        }
        // Approval quick keys from anywhere in the room (composer empty).
        if self.pending_approval.is_some()
            && self.logged_in
            && self.pane == "room"
            && self.input.is_empty()
        {
            if let Key::Char(c @ ('1' | '2' | '3')) = key {
                let decision = match c {
                    '1' => "allow",
                    '2' => "always",
                    _ => "deny",
                };
                return self.decide(decision);
            }
        }
        if self.input_active() {
            return self.handle_input_key(key);
        }
        if !self.logged_in {
            return Vec::new();
        }
        match key {
            Key::Char('q') => return vec![Effect::Quit],
            Key::Char('r') => return self.refresh_effects(),
            Key::Char(c @ '1'..='7') => {
                let pane = PANE_ORDER[(c as u8 - b'1') as usize];
                return self.go(pane);
            }
            Key::Char('a') => return self.decide("allow"),
            Key::Char('d') => return self.decide("deny"),
            Key::Char('x') => return self.stop_all(),
            Key::Char('o') => {
                if self.pane == "room" {
                    self.expanded = !self.expanded;
                    return self.room_load_effect();
                }
                return Vec::new();
            }
            Key::Tab | Key::BackTab => {
                self.cycle_focus(key == Key::Tab);
                return Vec::new();
            }
            Key::PageUp | Key::PageDown => {
                self.page_scroll(key == Key::PageUp);
                return Vec::new();
            }
            Key::Up
            | Key::Down
            | Key::Left
            | Key::Right
            | Key::Enter
            | Key::Esc
            | Key::Backspace => return self.handle_arrow(key),
            _ => return Vec::new(),
        }
    }

    fn cycle_focus(&mut self, forward: bool) {
        let mut regions: Vec<String> = vec!["nav".into()];
        match self.pane.as_str() {
            "chat" => regions.extend(
                [
                    "harness-claude",
                    "harness-codex",
                    "harness-hermes",
                    "chat-new",
                    "chat-resume",
                ]
                .iter()
                .map(|s| s.to_string()),
            ),
            "room" => {
                regions = vec!["room-input".into()];
                if self.pending_approval.is_some() {
                    regions.extend(
                        ["room-approve", "room-always", "room-deny", "room-stop"]
                            .iter()
                            .map(|s| s.to_string()),
                    );
                }
            }
            "monitoring" => regions.extend(["mon-table".into(), "mon-logs".into()]),
            pane => regions.push(pane.to_string()),
        }
        let i = regions.iter().position(|r| *r == self.focus).unwrap_or(0);
        let n = regions.len();
        let next = if forward {
            (i + 1) % n
        } else {
            (i + n - 1) % n
        };
        self.focus = regions[next].clone();
    }

    fn page_scroll(&mut self, up: bool) {
        let step = 10usize;
        if self.pane == "room" {
            if up {
                self.room_scroll += step;
            } else {
                self.room_scroll = self.room_scroll.saturating_sub(step);
            }
        } else if self.focus == "mon-logs" {
            if up {
                self.mon_log_scroll += step;
            } else {
                self.mon_log_scroll = self.mon_log_scroll.saturating_sub(step);
            }
        } else {
            let pane = self.pane.clone();
            let cur = *self.scroll.get(&pane).unwrap_or(&0);
            let next = if up {
                cur.saturating_sub(step)
            } else {
                cur + step
            };
            self.scroll.insert(pane, next);
        }
    }

    fn handle_input_key(&mut self, key: Key) -> Vec<Effect> {
        let fid = self.focus.clone();
        // completion list navigation
        if fid == "room-input" && !room::completions(&self.input).is_empty() {
            let cands = room::completions(&self.input);
            match key {
                Key::Down => {
                    self.completion_idx = (self.completion_idx + 1).min(cands.len() - 1);
                    return Vec::new();
                }
                Key::Up => {
                    self.completion_idx = self.completion_idx.saturating_sub(1);
                    return Vec::new();
                }
                Key::Esc => {
                    // hide by clearing the trigger tail is destructive;
                    // Python hides the list. We mark via a sentinel:
                    // completion list derives from input, so Esc here
                    // falls through to room Esc handling instead.
                }
                _ => {}
            }
        }
        if fid == "room-input" && key == Key::Esc && !room::busy_members(&self.members()).is_empty()
        {
            return self.stop_all(); // Claude-style Esc interrupt
        }
        match key {
            Key::Char(c) => {
                if fid == "login-user" {
                    self.login_user.push(c);
                } else if fid == "login-pass" {
                    self.login_pass.push(c);
                } else if let Some((text, cursor)) = self.edit_target() {
                    text.insert(*cursor, c);
                    *cursor += c.len_utf8();
                    self.completion_idx = 0;
                }
                Vec::new()
            }
            Key::Backspace => {
                if fid == "login-user" {
                    self.login_user.pop();
                } else if fid == "login-pass" {
                    self.login_pass.pop();
                } else if let Some((text, cursor)) = self.edit_target() {
                    if *cursor > 0 {
                        let prev = text[..*cursor].chars().last().unwrap();
                        let start = *cursor - prev.len_utf8();
                        text.drain(start..*cursor);
                        *cursor = start;
                    }
                }
                Vec::new()
            }
            Key::Delete => {
                if let Some((text, cursor)) = self.edit_target() {
                    if *cursor < text.len() {
                        let next = text[*cursor..].chars().next().unwrap();
                        text.drain(*cursor..*cursor + next.len_utf8());
                    }
                }
                Vec::new()
            }
            Key::Left => {
                if let Some((text, cursor)) = self.edit_target() {
                    if *cursor > 0 {
                        *cursor -= text[..*cursor].chars().last().unwrap().len_utf8();
                    }
                }
                Vec::new()
            }
            Key::Right => {
                if let Some((text, cursor)) = self.edit_target() {
                    if *cursor < text.len() {
                        *cursor += text[*cursor..].chars().next().unwrap().len_utf8();
                    }
                }
                Vec::new()
            }
            Key::Home | Key::Ctrl('a') => {
                if let Some((_, cursor)) = self.edit_target() {
                    *cursor = 0;
                }
                Vec::new()
            }
            Key::End | Key::Ctrl('e') => {
                if let Some((text, cursor)) = self.edit_target() {
                    *cursor = text.len();
                }
                Vec::new()
            }
            Key::Ctrl('u') => {
                if let Some((text, cursor)) = self.edit_target() {
                    text.drain(..*cursor);
                    *cursor = 0;
                }
                Vec::new()
            }
            Key::Ctrl('k') => {
                if let Some((text, cursor)) = self.edit_target() {
                    text.truncate(*cursor);
                }
                Vec::new()
            }
            Key::Ctrl('w') => {
                if let Some((text, cursor)) = self.edit_target() {
                    let before = &text[..*cursor];
                    let trimmed = before.trim_end();
                    let cut = trimmed.rfind(' ').map(|i| i + 1).unwrap_or(0);
                    text.drain(cut..*cursor);
                    *cursor = cut;
                }
                Vec::new()
            }
            Key::Enter => {
                if fid == "login-user" {
                    self.focus = "login-pass".into();
                    Vec::new()
                } else if fid == "login-pass" {
                    self.submit_login()
                } else {
                    self.room_send()
                }
            }
            Key::Up | Key::Down | Key::Esc => {
                if fid.starts_with("login-") {
                    if key == Key::Esc {
                        return Vec::new();
                    }
                    self.focus = if fid == "login-user" {
                        "login-pass".into()
                    } else {
                        "login-user".into()
                    };
                    return Vec::new();
                }
                if fid == "room-input" && key != Key::Esc {
                    if key == Key::Up && !self.queue.is_empty() {
                        // Claude-style: Up takes queued message back.
                        self.input = self.queue.pop().unwrap();
                        self.input_cursor = self.input.len();
                    } else if !self.history.is_empty()
                        && (self.input.is_empty() || self.hist_idx.is_some())
                    {
                        if self.hist_idx.is_none() {
                            self.hist_idx = Some(self.history.len());
                        }
                        let idx =
                            self.hist_idx.unwrap() as i64 + if key == Key::Up { -1 } else { 1 };
                        let idx = idx.clamp(0, self.history.len() as i64) as usize;
                        self.hist_idx = Some(idx);
                        self.input = if idx < self.history.len() {
                            self.history[idx].clone()
                        } else {
                            String::new()
                        };
                        self.input_cursor = self.input.len();
                    } else if key == Key::Up {
                        self.room_scroll += 1;
                    } else {
                        self.room_scroll = self.room_scroll.saturating_sub(1);
                    }
                    return Vec::new();
                }
                // Esc
                if self.pane == "room" {
                    self.exit_room()
                } else {
                    self.back_to_sidebar();
                    Vec::new()
                }
            }
            Key::PageUp | Key::PageDown => {
                self.page_scroll(key == Key::PageUp);
                Vec::new()
            }
            Key::Tab | Key::BackTab => {
                self.cycle_focus(key == Key::Tab);
                Vec::new()
            }
            _ => Vec::new(),
        }
    }

    fn handle_arrow(&mut self, key: Key) -> Vec<Effect> {
        let fid = self.focus.clone();
        let pane = self.pane.clone();
        if fid == "nav" {
            match key {
                Key::Up => self.nav_idx = self.nav_idx.saturating_sub(1),
                Key::Down => self.nav_idx = (self.nav_idx + 1).min(PANE_ORDER.len() - 1),
                Key::Enter | Key::Right => return self.open_pane(PANE_ORDER[self.nav_idx]),
                _ => {}
            }
            return Vec::new();
        }
        if matches!(key, Key::Esc | Key::Backspace) {
            if pane == "room" && key == Key::Esc {
                return self.exit_room();
            }
            self.back_to_sidebar();
            return Vec::new();
        }
        if let Some(h) = fid.strip_prefix("harness-") {
            let i = HARNESSES.iter().position(|x| *x == h).unwrap_or(0);
            match key {
                Key::Enter => self.pick_harness(i),
                Key::Right => {
                    self.focus = format!("harness-{}", HARNESSES[(i + 1).min(2)]);
                }
                Key::Left => {
                    if i == 0 {
                        self.back_to_sidebar();
                    } else {
                        self.focus = format!("harness-{}", HARNESSES[i - 1]);
                    }
                }
                Key::Down => self.focus = "chat-new".into(),
                Key::Up => self.back_to_sidebar(),
                _ => {}
            }
            return Vec::new();
        }
        if fid == "chat-new" || fid == "chat-resume" {
            match key {
                Key::Enter => {
                    return self.launch(if fid == "chat-new" { "new" } else { "resume" });
                }
                Key::Down => {
                    self.focus = if fid == "chat-new" {
                        "chat-resume".into()
                    } else {
                        "chat-new".into()
                    };
                }
                Key::Up => {
                    self.focus = if fid == "chat-new" {
                        format!("harness-{}", HARNESSES[self.harness])
                    } else {
                        "chat-new".into()
                    };
                }
                Key::Left => self.back_to_sidebar(),
                Key::Right => {
                    self.focus = format!("harness-{}", HARNESSES[self.harness]);
                }
                _ => {}
            }
            return Vec::new();
        }
        if fid == "room-list" {
            match key {
                Key::Enter => return self.pick_room(self.room_list_idx),
                Key::Up => {
                    if self.room_list_idx == 0 {
                        self.focus = "room-input".into();
                    } else {
                        self.room_list_idx -= 1;
                    }
                }
                Key::Down => {
                    self.room_list_idx =
                        (self.room_list_idx + 1).min(self.rooms.len().saturating_sub(1));
                }
                _ => {}
            }
            return Vec::new();
        }
        let approval_order = ["room-approve", "room-always", "room-deny", "room-stop"];
        if approval_order.contains(&fid.as_str()) {
            match key {
                Key::Enter => {
                    return match fid.as_str() {
                        "room-approve" => self.decide("allow"),
                        "room-always" => self.decide("always"),
                        "room-deny" => self.decide("deny"),
                        _ => self.stop_all(),
                    };
                }
                Key::Up | Key::Down => {
                    let i = approval_order.iter().position(|x| *x == fid).unwrap();
                    let step = if key == Key::Down {
                        1
                    } else {
                        approval_order.len() - 1
                    };
                    self.focus = approval_order[(i + step) % approval_order.len()].into();
                }
                Key::Left => self.focus = "room-input".into(),
                Key::Right => {
                    let i = approval_order.iter().position(|x| *x == fid).unwrap();
                    if i + 1 < approval_order.len() {
                        self.focus = approval_order[i + 1].into();
                    }
                }
                _ => {}
            }
            return Vec::new();
        }
        if fid == "side-refresh" {
            match key {
                Key::Enter => return self.refresh_effects(),
                Key::Up => {
                    self.back_to_sidebar();
                    self.nav_idx = self.nav_idx.saturating_sub(1);
                }
                Key::Down => {
                    self.back_to_sidebar();
                    self.nav_idx = (self.nav_idx + 1).min(PANE_ORDER.len() - 1);
                }
                _ => {}
            }
            return Vec::new();
        }
        if fid == "login-btn" {
            match key {
                Key::Enter => return self.submit_login(),
                Key::Up => self.focus = "login-pass".into(),
                _ => {}
            }
            return Vec::new();
        }
        // monitoring regions
        if pane == "monitoring" && (fid == "mon-table" || fid == "mon-logs") {
            match (fid.as_str(), key) {
                ("mon-table", Key::Up) => self.mon_cursor = self.mon_cursor.saturating_sub(1),
                ("mon-table", Key::Down) => self.mon_cursor += 1,
                ("mon-table", Key::Enter) | ("mon-table", Key::Right) => {
                    self.focus = "mon-logs".into()
                }
                ("mon-logs", Key::Up) => self.mon_log_scroll += 1,
                ("mon-logs", Key::Down) => {
                    self.mon_log_scroll = self.mon_log_scroll.saturating_sub(1)
                }
                ("mon-logs", Key::Left) => self.focus = "mon-table".into(),
                _ => {}
            }
            return Vec::new();
        }
        // Scroller pane / focus lost (tap): arrows drive the sidebar,
        // Enter/Right enter the pane. Scrolling the pane itself is
        // PageUp/PageDown + wheel; Up/Down here mirrors Python, where
        // a scroller focus hands arrows back to the nav.
        match key {
            Key::Up => {
                if fid == "room-log" || fid == "room-board" {
                    self.room_scroll += 1;
                } else {
                    self.back_to_sidebar();
                    self.nav_idx = self.nav_idx.saturating_sub(1);
                }
            }
            Key::Down => {
                if fid == "room-log" || fid == "room-board" {
                    self.room_scroll = self.room_scroll.saturating_sub(1);
                } else {
                    self.back_to_sidebar();
                    self.nav_idx = (self.nav_idx + 1).min(PANE_ORDER.len() - 1);
                }
            }
            Key::Enter => {
                if fid == "room-log" || fid == "room-board" {
                    self.focus = "room-input".into();
                } else {
                    self.focus = Self::pane_focus(&pane).to_string();
                }
            }
            Key::Left => self.back_to_sidebar(),
            Key::Right => self.focus = Self::pane_focus(&pane).to_string(),
            _ => {}
        }
        Vec::new()
    }

    pub fn handle_mouse(
        &mut self,
        x: usize,
        y: usize,
        button: u32,
        press: bool,
        hits: &[Hit],
    ) -> Vec<Effect> {
        if button == 64 || button == 65 {
            // wheel
            if press {
                self.page_scroll(button == 64);
            }
            return Vec::new();
        }
        if !press || button != 0 {
            return Vec::new();
        }
        for hit in hits {
            if x >= hit.x && x < hit.x + hit.w && y >= hit.y && y < hit.y + hit.h {
                return match &hit.action {
                    HitAction::Nav(pane) => {
                        let pane = pane.clone();
                        self.open_pane(&pane)
                    }
                    HitAction::Harness(i) => {
                        self.pick_harness(*i);
                        self.focus = format!("harness-{}", HARNESSES[*i]);
                        Vec::new()
                    }
                    HitAction::ChatNew => self.launch("new"),
                    HitAction::ChatResume => self.launch("resume"),
                    HitAction::Refresh => self.refresh_effects(),
                    HitAction::Approval(d) => self.decide(&d.clone()),
                    HitAction::RoomItem(i) => self.pick_room(*i),
                    HitAction::Focus(id) => {
                        self.focus = id.clone();
                        Vec::new()
                    }
                    HitAction::LoginBtn => self.submit_login(),
                };
            }
        }
        // Tap elsewhere: focus lands on the pane (arrows still recover).
        if self.logged_in && self.pane != "room" {
            self.focus = self.pane.clone();
        } else if self.pane == "room" {
            self.focus = "room-log".into();
        }
        Vec::new()
    }

    // ------------------------------------------------------------ actions
    pub fn pick_harness(&mut self, i: usize) {
        self.harness = i;
        self.chat_status.clear();
    }

    pub fn launch(&mut self, mode: &str) -> Vec<Effect> {
        self.pending_launch = Some(mode.to_string());
        vec![call(
            "launch_spec",
            "launch_spec",
            obj(vec![
                ("harness", s(HARNESSES[self.harness])),
                ("mode", s(mode)),
            ]),
        )]
    }

    pub fn on_launched(&mut self, ok: bool, message: String) {
        self.chat_status = message;
        self.focus = "chat-new".into();
        self.pending_launch = None;
        let _ = ok;
    }

    fn submit_login(&mut self) -> Vec<Effect> {
        vec![call(
            "login",
            "login",
            obj(vec![
                ("username", s(&self.login_user.trim().to_string())),
                ("password", s(&self.login_pass)),
            ]),
        )]
    }

    pub fn members(&self) -> Vec<Value> {
        self.room_detail
            .get("members")
            .and_then(|v| v.as_arr())
            .cloned()
            .unwrap_or_default()
    }

    fn room_send(&mut self) -> Vec<Effect> {
        let text = self.input.trim().to_string();
        if text.is_empty() || self.room_id.is_none() {
            return Vec::new();
        }
        // Enter on a partial @mention//slash completes it first.
        let cands = room::completions(&text);
        if !cands.is_empty() && !cands.iter().any(|(c, _)| text.ends_with(c.as_str())) {
            let idx = self.completion_idx.min(cands.len() - 1);
            self.apply_completion(&cands[idx].0.clone());
            return Vec::new();
        }
        self.input.clear();
        self.input_cursor = 0;
        self.history.push(text.clone());
        self.hist_idx = None;
        if text.starts_with('/') {
            if let Some(effects) = self.room_slash(&text) {
                return effects;
            }
        }
        if !room::busy_members(&self.members()).is_empty() {
            self.queue.push(text);
            return Vec::new();
        }
        let id = self.room_id.clone().unwrap();
        vec![call(
            "room_post",
            "room_post",
            obj(vec![("room_id", s(&id)), ("content", s(&text))]),
        )]
    }

    fn apply_completion(&mut self, value: &str) {
        if value.starts_with('@') {
            if let Some(at) = self.input.rfind('@') {
                self.input.truncate(at);
                self.input.push_str(value);
                self.input.push(' ');
            }
        } else {
            self.input = format!("{value} ");
        }
        self.input_cursor = self.input.len();
        self.completion_idx = 0;
    }

    fn room_slash(&mut self, text: &str) -> Option<Vec<Effect>> {
        let cmd = text.split_whitespace().next().unwrap_or("").to_lowercase();
        match cmd.as_str() {
            "/stop" => Some(self.stop_all()),
            "/status" => {
                self.side_status = crate::term::strip_ansi(&room::status_line(
                    &self.room_detail,
                    self.queue.len(),
                    false,
                ));
                Some(Vec::new())
            }
            "/board" => {
                self.show_board = !self.show_board;
                Some(Vec::new())
            }
            "/new" => {
                let title = text[4..].trim();
                let title = if title.is_empty() { "New room" } else { title };
                Some(vec![call(
                    "room_create",
                    "room_create",
                    obj(vec![("title", s(title)), ("cwd", s(""))]),
                )])
            }
            "/rooms" => {
                self.show_rooms = !self.show_rooms;
                if self.show_rooms {
                    self.focus = "room-list".into();
                }
                Some(Vec::new())
            }
            "/approve" => Some(self.decide("allow")),
            "/deny" => Some(self.decide("deny")),
            "/clear" => {
                self.cleared_seq = self
                    .room_items
                    .iter()
                    .filter_map(|m| m.get("seq").and_then(|v| v.as_f64()))
                    .fold(0.0, f64::max);
                Some(Vec::new())
            }
            "/help" => {
                self.side_status = format!(
                    "Commands  {}",
                    room::SLASH
                        .iter()
                        .map(|(c, d)| format!("{c} {d}"))
                        .collect::<Vec<_>>()
                        .join("  ")
                );
                Some(Vec::new())
            }
            _ => None,
        }
    }

    fn decide(&mut self, decision: &str) -> Vec<Effect> {
        if decision == "stop" {
            return self.stop_all();
        }
        match (&self.room_id, &self.pending_approval) {
            (Some(room_id), Some(approval)) => {
                let approval_id = approval.get("id").map(|v| v.display()).unwrap_or_default();
                vec![call(
                    "room_approval",
                    "room_approval",
                    obj(vec![
                        ("room_id", s(room_id)),
                        ("approval_id", s(&approval_id)),
                        ("decision", s(decision)),
                    ]),
                )]
            }
            _ => Vec::new(),
        }
    }

    fn stop_all(&mut self) -> Vec<Effect> {
        match &self.room_id {
            Some(id) => vec![call(
                "room_stop",
                "room_stop_all",
                obj(vec![("room_id", s(id))]),
            )],
            None => Vec::new(),
        }
    }

    fn pick_room(&mut self, idx: usize) -> Vec<Effect> {
        if idx >= self.rooms.len() {
            return Vec::new();
        }
        self.room_list_idx = idx;
        self.room_id = self.rooms[idx].get("id").map(|v| v.display());
        self.show_rooms = false;
        self.focus = "room-input".into();
        self.room_scroll = 0;
        self.room_load_effect()
    }

    // ---------------------------------------------------------- responses
    pub fn on_response(&mut self, tag: &str, result: Result<Value, String>) -> Vec<Effect> {
        match (tag, result) {
            ("auth", Ok(v)) => {
                self.loading = false;
                if v.get("ok").map(|x| x.truthy()).unwrap_or(false) {
                    self.logged_in = true;
                    self.username = v
                        .get("username")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .into();
                    self.pane = "overview".into();
                    self.focus = "nav".into();
                    self.refresh_effects()
                } else {
                    self.pane = "login".into();
                    self.focus = "login-user".into();
                    Vec::new()
                }
            }
            ("login", Ok(v)) => {
                self.logged_in = true;
                self.loading = false;
                self.username = v
                    .get("username")
                    .and_then(|x| x.as_str())
                    .unwrap_or("")
                    .into();
                self.login_pass.clear();
                self.login_error.clear();
                self.pane = "overview".into();
                self.focus = "nav".into();
                self.refresh_effects()
            }
            ("login", Err(e)) => {
                self.login_error = format!("Sign-in failed: {e}");
                Vec::new()
            }
            ("overview", Ok(v)) => {
                if let Some(overview) = v.get("overview") {
                    self.overview = overview.clone();
                }
                if let Some(usage) = v.get("usage") {
                    self.usage = usage.clone();
                }
                self.side_status.clear();
                Vec::new()
            }
            ("monitoring", Ok(v)) => {
                if let Some(live) = v.get("live") {
                    self.live = live.clone();
                }
                if let Some(logs) = v.get("logs") {
                    self.logs = logs.clone();
                }
                Vec::new()
            }
            ("rooms", Ok(v)) => {
                self.rooms = v
                    .get("rooms")
                    .and_then(|x| x.as_arr())
                    .cloned()
                    .unwrap_or_default();
                if self.room_list_idx >= self.rooms.len() {
                    self.room_list_idx = self.rooms.len().saturating_sub(1);
                }
                if self.room_id.is_none() && !self.rooms.is_empty() {
                    self.room_id = self.rooms[0].get("id").map(|x| x.display());
                    return self.room_load_effect();
                }
                Vec::new()
            }
            ("room_load", Ok(v)) => {
                if let Some(timeline) = v.get("timeline") {
                    self.room_items = timeline
                        .get("items")
                        .or_else(|| timeline.get("messages"))
                        .and_then(|x| x.as_arr())
                        .cloned()
                        .unwrap_or_default();
                }
                if let Some(tasks) = v.get("tasks") {
                    self.room_tasks = tasks.clone();
                }
                if let Some(detail) = v.get("detail") {
                    if detail.as_obj().map(|o| !o.is_empty()).unwrap_or(false) {
                        self.room_detail = detail.clone();
                    }
                }
                let approvals = v
                    .get("approvals")
                    .and_then(|a| a.get("approvals"))
                    .and_then(|x| x.as_arr())
                    .cloned()
                    .unwrap_or_default();
                self.pending_approval = approvals
                    .iter()
                    .find(|a| {
                        let state = a
                            .get("decision")
                            .or_else(|| a.get("status"))
                            .and_then(|x| x.as_str())
                            .unwrap_or("pending")
                            .to_lowercase();
                        matches!(state.as_str(), "pending" | "awaiting" | "")
                    })
                    .cloned();
                if self.pending_approval.is_some() && !self.approval_focused {
                    self.approval_focused = true;
                    if self.pane == "room" {
                        self.focus = "room-approve".into();
                    }
                }
                if self.pending_approval.is_none() {
                    self.approval_focused = false;
                    if self.focus.starts_with("room-")
                        && self.focus != "room-input"
                        && self.focus != "room-list"
                    {
                        self.focus = "room-input".into();
                    }
                }
                // flush queued message when room goes idle
                if !self.queue.is_empty() && room::busy_members(&self.members()).is_empty() {
                    if let Some(id) = self.room_id.clone() {
                        let text = self.queue.remove(0);
                        return vec![call(
                            "room_post",
                            "room_post",
                            obj(vec![("room_id", s(&id)), ("content", s(&text))]),
                        )];
                    }
                }
                Vec::new()
            }
            ("room_create", Ok(v)) => {
                let room_obj = v.get("room").cloned().unwrap_or(v);
                if let Some(id) = room_obj.get("id") {
                    self.room_id = Some(id.display());
                }
                self.cleared_seq = 0.0;
                self.room_load_effect()
            }
            ("room_post" | "room_approval" | "room_stop", Ok(_)) => {
                if tag == "room_approval" {
                    self.pending_approval = None;
                    self.approval_focused = false;
                    self.focus = "room-input".into();
                }
                self.room_load_effect()
            }
            ("launch_spec", Err(e)) => {
                self.chat_status = format!("Launch failed: {e}");
                self.pending_launch = None;
                Vec::new()
            }
            (_, Err(e)) => {
                self.side_status = format!("Error: {e}");
                if tag == "room_post" {
                    self.side_status = format!("Send failed: {e}");
                }
                Vec::new()
            }
            _ => Vec::new(),
        }
    }

    // ------------------------------------------------------------ render
    pub fn frame(&self, w: usize, h: usize) -> Frame {
        if w < 20 || h < 8 {
            let lines = (0..h)
                .map(|i| {
                    pad(
                        &if i == 0 {
                            paint_bold("Atlas", ACCENT)
                        } else {
                            String::new()
                        },
                        w,
                    )
                })
                .collect();
            return Frame {
                lines,
                hits: Vec::new(),
                cursor: None,
            };
        }
        if self.logged_in && self.pane == "room" {
            self.room_frame(w, h)
        } else {
            self.shell_frame(w, h)
        }
    }

    fn cell(&self, content: &str, width: usize, bg_colour: &str) -> String {
        format!("{}{}{}", bg(bg_colour), pad(content, width), RESET)
    }

    fn shell_frame(&self, w: usize, h: usize) -> Frame {
        let narrow = w < 110;
        let sw = if narrow { 26 } else { 30 }.min(w / 2);
        let mw = w - sw;
        let body_h = h - 3;
        let mut hits: Vec<Hit> = Vec::new();
        // header
        let clock = now_hm();
        let header_left = format!(
            " {}  {}",
            paint_bold("Atlas", ACCENT),
            paint("terminal dashboard", DIM)
        );
        let header = format!(
            "{}{}{}",
            bg(PANEL),
            pad(
                &format!(
                    "{}{}{}",
                    header_left,
                    " ".repeat(w.saturating_sub(visible_width(&header_left) + clock.len() + 1)),
                    paint(&clock, DIM)
                ),
                w
            ),
            RESET
        );

        // sidebar
        let mut side: Vec<String> = Vec::new();
        side.push(format!(
            "{}  {}",
            paint_bold("ATLAS", ACCENT),
            paint("tui", DIM)
        ));
        let mut pane_idx = 0usize;
        for (group, items) in NAV {
            side.push(paint_bold(group, DIM));
            for (pid, label) in *items {
                let y = 1 + side.len();
                hits.push(Hit {
                    x: 0,
                    y,
                    w: sw,
                    h: 1,
                    action: HitAction::Nav(pid.to_string()),
                });
                let selected = pane_idx == self.nav_idx;
                let active = self.pane == *pid;
                let text = format!("  {label}");
                let line = if selected && self.focus == "nav" {
                    format!(
                        "{}{}{}{}",
                        bg(BORDER),
                        fg(ACCENT2),
                        pad(&text, sw - 2),
                        RESET
                    )
                } else if active {
                    paint_bold(&text, ACCENT2)
                } else {
                    paint(&text, TEXT)
                };
                side.push(line);
                pane_idx += 1;
            }
        }
        side.push(String::new());
        let refresh_y = 1 + side.len();
        hits.push(Hit {
            x: 0,
            y: refresh_y,
            w: sw,
            h: 1,
            action: HitAction::Refresh,
        });
        let refresh_label = if self.focus == "side-refresh" {
            format!("{}{} Refresh {}", bg(ACCENT), fg("#140b04"), RESET)
        } else {
            format!("{} Refresh {}", bg(BORDER), RESET)
        };
        side.push(refresh_label);
        if !narrow {
            side.push(String::new());
            for line in self.side_status_lines() {
                side.push(paint(&line, DIM));
            }
        }

        // main pane
        let (main_lines, main_hits, main_cursor) = self.main_pane(mw, body_h, sw);
        hits.extend(main_hits);
        let cursor = main_cursor;

        let mut lines: Vec<String> = vec![header];
        for i in 0..body_h {
            let side_line = side.get(i).cloned().unwrap_or_default();
            let main_line = main_lines.get(i).cloned().unwrap_or_default();
            lines.push(format!(
                "{}{}",
                self.cell(&format!(" {side_line}"), sw, PANEL),
                self.cell(&main_line, mw, BG)
            ));
        }
        let hints = if narrow {
            " ↑↓ · Enter · ←→ · Esc back · q quit"
        } else {
            " ↑↓ navigate · Enter open/select/send · ←→ panels/harness · Esc back · tap/click works · q quit"
        };
        lines.push(self.cell(&paint(hints, DIM), w, PANEL));
        let footer = " q quit   r refresh   1-7 panes   a approve   d deny   x stop-all   o expand";
        lines.push(self.cell(&paint(footer, DIM), w, PANEL));
        Frame {
            lines,
            hits,
            cursor,
        }
    }

    fn side_status_lines(&self) -> Vec<String> {
        if !self.side_status.is_empty() {
            return wrap_text(&self.side_status, 26);
        }
        let (provider, model, keys) = self.provider_model_keys();
        vec![
            provider,
            model,
            format!(
                "keys {}/{} healthy",
                keys.get("healthy")
                    .map(|v| v.display())
                    .unwrap_or_else(|| "—".into()),
                keys.get("total")
                    .map(|v| v.display())
                    .unwrap_or_else(|| "—".into())
            ),
        ]
    }

    fn provider_model_keys(&self) -> (String, String, Value) {
        let live = self.overview.get("live").cloned().unwrap_or(Value::Null);
        let keys = live.get("keys").cloned().unwrap_or(Value::Null);
        let rp = self
            .overview
            .get("runtime_provider")
            .cloned()
            .unwrap_or(Value::Null);
        let cfg = self.overview.get("config").cloned().unwrap_or(Value::Null);
        let provider = rp
            .get("provider")
            .and_then(|v| v.as_str())
            .or_else(|| cfg.get("provider").and_then(|v| v.as_str()))
            .unwrap_or("—")
            .to_string();
        let model = rp
            .get("model")
            .and_then(|v| v.as_str())
            .or_else(|| cfg.get("default_model").and_then(|v| v.as_str()))
            .unwrap_or("—")
            .to_string();
        (provider, model, keys)
    }

    fn main_pane(
        &self,
        mw: usize,
        body_h: usize,
        x_off: usize,
    ) -> (Vec<String>, Vec<Hit>, Option<(usize, usize)>) {
        let inner = mw.saturating_sub(4);
        let mut hits = Vec::new();
        let mut cursor = None;
        let title = |t: &str| paint_bold(t, ACCENT2);
        let mut lines: Vec<String> = Vec::new();
        match self.pane.as_str() {
            "login" => {
                lines.push(String::new());
                lines.push(format!(
                    "  {}  {}",
                    paint_bold("ATLAS", ACCENT),
                    paint("sign in", TEXT)
                ));
                lines.push(paint(
                    "  Local mode needs no sign-in; this form is only for a remote ATLAS_TUI_URL.",
                    DIM,
                ));
                lines.push(String::new());
                let user_y = 1 + lines.len();
                hits.push(Hit {
                    x: x_off,
                    y: user_y,
                    w: mw,
                    h: 1,
                    action: HitAction::Focus("login-user".into()),
                });
                lines.push(self.input_line(
                    "Username",
                    &self.login_user,
                    false,
                    self.focus == "login-user",
                    inner,
                ));
                if self.focus == "login-user" {
                    cursor = Some((x_off + 4 + self.login_user.chars().count(), user_y));
                }
                let pass_y = 1 + lines.len();
                hits.push(Hit {
                    x: x_off,
                    y: pass_y,
                    w: mw,
                    h: 1,
                    action: HitAction::Focus("login-pass".into()),
                });
                lines.push(self.input_line(
                    "Password",
                    &self.login_pass,
                    true,
                    self.focus == "login-pass",
                    inner,
                ));
                if self.focus == "login-pass" {
                    cursor = Some((x_off + 4 + self.login_pass.chars().count(), pass_y));
                }
                lines.push(String::new());
                let btn_y = 1 + lines.len();
                hits.push(Hit {
                    x: x_off,
                    y: btn_y,
                    w: 14,
                    h: 1,
                    action: HitAction::LoginBtn,
                });
                lines.push(format!(
                    "  {}",
                    self.button("Sign in", true, self.focus == "login-btn")
                ));
                if !self.login_error.is_empty() {
                    lines.push(paint(&format!("  {}", self.login_error), ACCENT));
                }
            }
            "chat" => {
                lines.push(format!("  {}", title("Chat — native harness")));
                lines.push(String::new());
                // harness buttons
                let mut row = String::from("  ");
                let mut x = x_off + 2;
                for (i, label) in HARNESS_LABEL.iter().enumerate() {
                    let btn = self.button(
                        label,
                        i == self.harness,
                        self.focus == format!("harness-{}", HARNESSES[i]),
                    );
                    let bw = visible_width(&btn);
                    hits.push(Hit {
                        x,
                        y: 3,
                        w: bw,
                        h: 1,
                        action: HitAction::Harness(i),
                    });
                    row.push_str(&btn);
                    row.push(' ');
                    x += bw + 1;
                }
                lines.push(row);
                lines.push(String::new());
                for l in wrap_text(
                    "Pick a harness, then New or Resume. Everything after that is the real Claude/Codex/Hermes TUI — exit there to come back to Atlas.",
                    inner,
                ) {
                    lines.push(format!("  {}", paint(&l, DIM)));
                }
                lines.push(String::new());
                let new_y = 1 + lines.len();
                hits.push(Hit {
                    x: x_off + 2,
                    y: new_y,
                    w: 40.min(inner),
                    h: 1,
                    action: HitAction::ChatNew,
                });
                lines.push(format!(
                    "  {}",
                    self.button(&pad("New session", 38), true, self.focus == "chat-new")
                ));
                let resume_y = 1 + lines.len();
                hits.push(Hit {
                    x: x_off + 2,
                    y: resume_y,
                    w: 40.min(inner),
                    h: 1,
                    action: HitAction::ChatResume,
                });
                lines.push(format!(
                    "  {}",
                    self.button(
                        &pad("Resume session…", 38),
                        false,
                        self.focus == "chat-resume"
                    )
                ));
                lines.push(String::new());
                if !self.chat_status.is_empty() {
                    for l in wrap_text(&self.chat_status, inner) {
                        lines.push(format!("  {}", paint(&l, ACCENT)));
                    }
                }
            }
            "monitoring" => {
                lines.push(format!("  {}", title("Monitoring")));
                let summary = self.live.get("summary").cloned().unwrap_or(Value::Null);
                lines.push(format!(
                    "  {} {} requests · {} failed · avg latency {}",
                    paint_bold("Session", TEXT),
                    summary
                        .get("total")
                        .map(|v| v.display())
                        .unwrap_or_else(|| "—".into()),
                    summary
                        .get("failed")
                        .map(|v| v.display())
                        .unwrap_or_else(|| "—".into()),
                    summary
                        .get("avg_latency_ms")
                        .map(|v| v.fmt(" ms"))
                        .unwrap_or_else(|| "—".into()),
                ));
                lines.push(String::new());
                let table_y = 1 + lines.len();
                hits.push(Hit {
                    x: x_off,
                    y: table_y,
                    w: mw,
                    h: 8,
                    action: HitAction::Focus("mon-table".into()),
                });
                lines.push(paint_bold(
                    &format!(
                        "  {:<10}{:<44}{:<10}{:<12}{}",
                        "Time", "Model", "Status", "Latency", "Tokens"
                    ),
                    DIM,
                ));
                let requests = self
                    .live
                    .get("requests")
                    .and_then(|v| v.as_arr())
                    .cloned()
                    .unwrap_or_default();
                let rows: Vec<&Value> = requests
                    .iter()
                    .rev()
                    .take(40)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect();
                let table_h = (body_h / 2).saturating_sub(4).max(3);
                let start = self
                    .mon_cursor
                    .saturating_sub(table_h - 1)
                    .min(rows.len().saturating_sub(table_h.min(rows.len())));
                for (i, req) in rows.iter().enumerate().skip(start).take(table_h) {
                    let ts = req.get("ts").or_else(|| req.get("time"));
                    let when = match ts {
                        Some(v) if v.as_f64().is_some() => {
                            local_hms_str(v.as_f64().unwrap() as i64)
                        }
                        Some(v) => v.display(),
                        None => String::new(),
                    };
                    let model = req.get("model").map(|v| v.display()).unwrap_or_default();
                    let status = req
                        .get("status")
                        .or_else(|| req.get("outcome"))
                        .map(|v| v.display())
                        .unwrap_or_default();
                    let latency = req
                        .get("duration_ms")
                        .or_else(|| req.get("latency_ms"))
                        .map(|v| v.fmt(" ms"))
                        .unwrap_or_else(|| "—".into());
                    let tokens = req
                        .get("tokens")
                        .or_else(|| req.get("total_tokens"))
                        .map(|v| v.fmt(""))
                        .unwrap_or_else(|| "—".into());
                    let row = format!(
                        "  {:<10}{:<44}{:<10}{:<12}{}",
                        truncate(&when, 10),
                        truncate(&room::sanitize(&model), 44),
                        status,
                        latency,
                        tokens
                    );
                    if i == self.mon_cursor && self.focus == "mon-table" {
                        lines.push(format!(
                            "{}{}{}{}",
                            bg(BORDER),
                            fg(ACCENT2),
                            pad(&row, mw - 2),
                            RESET
                        ));
                    } else {
                        lines.push(paint(&row, TEXT));
                    }
                }
                while lines.len() < body_h / 2 + 2 {
                    lines.push(String::new());
                }
                lines.push(format!("  {}", paint_bold("Logs", DIM)));
                let log_lines = self
                    .logs
                    .get("lines")
                    .and_then(|v| v.as_arr())
                    .cloned()
                    .unwrap_or_default();
                let rendered: Vec<String> = log_lines
                    .iter()
                    .map(|line| {
                        if line.as_obj().is_some() {
                            let level = line.get("level").map(|v| v.display()).unwrap_or_default();
                            let msg = line
                                .get("msg")
                                .or_else(|| line.get("message"))
                                .map(|v| v.display())
                                .unwrap_or_default();
                            format!("{level:<5} {}", room::sanitize(&msg))
                        } else {
                            room::sanitize(&line.display())
                        }
                        .chars()
                        .take(200)
                        .collect()
                    })
                    .collect();
                let avail = body_h.saturating_sub(lines.len());
                let end = rendered.len().saturating_sub(self.mon_log_scroll);
                let start = end.saturating_sub(avail);
                for l in &rendered[start.min(end)..end] {
                    lines.push(format!("  {}", paint(&truncate(l, inner), TEXT)));
                }
            }
            pane => {
                // overview / providers / settings / security scrollers
                let heading = match pane {
                    "overview" => "Overview",
                    "providers" => "Providers & Routing",
                    "settings" => "System Settings",
                    _ => "Security & Account",
                };
                lines.push(format!("  {}", title(heading)));
                lines.push(String::new());
                let content = self.pane_content(pane, inner);
                let scroll = *self.scroll.get(pane).unwrap_or(&0);
                let avail = body_h.saturating_sub(2);
                for l in content.iter().skip(scroll).take(avail) {
                    lines.push(format!("  {l}"));
                }
            }
        }
        lines.truncate(body_h);
        (lines, hits, cursor)
    }

    fn input_line(
        &self,
        placeholder: &str,
        value: &str,
        password: bool,
        focused: bool,
        width: usize,
    ) -> String {
        let shown = if value.is_empty() {
            paint(placeholder, DIM)
        } else if password {
            "•".repeat(value.chars().count())
        } else {
            room::sanitize(value)
        };
        let border = if focused { ACCENT } else { BORDER };
        format!(
            "  {}{}{}",
            paint("│ ", border),
            pad(&shown, width.saturating_sub(4).min(48)),
            paint(" │", border)
        )
    }

    fn button(&self, label: &str, primary: bool, focused: bool) -> String {
        if focused {
            format!(
                "{}{}{} {} {}",
                BOLD,
                bg(ACCENT),
                fg("#140b04"),
                label,
                RESET
            )
        } else if primary {
            format!("{}{} {} {}", bg("#b45a1b"), fg("#fff7ee"), label, RESET)
        } else {
            format!("{}{} {} {}", bg(BORDER), fg(TEXT), label, RESET)
        }
    }

    fn pane_content(&self, pane: &str, inner: usize) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        if self.overview == Value::Null {
            return vec![paint("Loading…", DIM)];
        }
        let live = self.overview.get("live").cloned().unwrap_or(Value::Null);
        let metrics = self.overview.get("metrics").cloned().unwrap_or(Value::Null);
        let cfg = self.overview.get("config").cloned().unwrap_or(Value::Null);
        let (provider, model, keys) = self.provider_model_keys();
        let kv = |k: &str, v: String| format!("{}  {}", paint_bold(k, TEXT), paint(&v, TEXT));
        match pane {
            "overview" => {
                let reachable = if live.get("reachable").map(|v| v.truthy()).unwrap_or(false) {
                    "healthy"
                } else {
                    "UNREACHABLE"
                };
                out.extend(wrap_text(
                    &format!(
                        "{}  {}   {}  {}   {}  {}",
                        paint_bold("Proxy", TEXT),
                        reachable,
                        paint_bold("Provider", TEXT),
                        provider,
                        paint_bold("Model", TEXT),
                        model
                    ),
                    inner,
                ));
                out.push(kv(
                    "Keys",
                    format!(
                        "{} healthy / {} total   cooling {}   suspended {}",
                        keys.get("healthy")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                        keys.get("total")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                        keys.get("cooling")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                        keys.get("suspended")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                    ),
                ));
                out.extend(wrap_text(
                    &format!(
                        "{}  {}   {}  {}   {}  {}   {}  {} req / {} failed",
                        paint_bold("Active requests", TEXT),
                        metrics
                            .get("active_requests")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                        paint_bold("Avg latency", TEXT),
                        metrics
                            .get("avg_latency_ms")
                            .map(|v| v.fmt(" ms"))
                            .unwrap_or_else(|| "—".into()),
                        paint_bold("Error rate", TEXT),
                        metrics
                            .get("error_rate_pct")
                            .map(|v| v.fmt("%"))
                            .unwrap_or_else(|| "—".into()),
                        paint_bold("Session", TEXT),
                        metrics
                            .get("session_requests")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                        metrics
                            .get("session_failed")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                    ),
                    inner,
                ));
                let harnesses = self
                    .usage
                    .get("harnesses")
                    .and_then(|v| v.as_arr())
                    .cloned()
                    .unwrap_or_default();
                if !harnesses.is_empty() {
                    out.push(String::new());
                    out.push(paint_bold("Usage by harness", TEXT));
                    let value_of = |h: &Value| {
                        h.get("total_tokens")
                            .or_else(|| h.get("tokens"))
                            .or_else(|| h.get("requests"))
                            .and_then(|v| v.as_f64())
                            .unwrap_or(0.0)
                    };
                    let peak = harnesses
                        .iter()
                        .map(value_of)
                        .fold(0.0f64, f64::max)
                        .max(1.0);
                    for h in &harnesses {
                        let name = h
                            .get("harness")
                            .or_else(|| h.get("agent"))
                            .map(|v| v.display())
                            .unwrap_or_else(|| "?".into());
                        let colour = match name.to_lowercase().as_str() {
                            "hermes" => "#d9a520",
                            "claude" => "#c97a52",
                            "codex" => "#f4ede3",
                            _ => TEXT,
                        };
                        out.push(format!(
                            "{} {}  {} sessions · {} req · {} tokens",
                            paint(&format!("{name:<8}"), colour),
                            bar(value_of(h), peak, 18),
                            h.get("sessions")
                                .map(|v| v.display())
                                .unwrap_or_else(|| "—".into()),
                            h.get("requests")
                                .map(|v| v.display())
                                .unwrap_or_else(|| "—".into()),
                            h.get("total_tokens")
                                .or_else(|| h.get("tokens"))
                                .map(|v| v.display())
                                .unwrap_or_else(|| "—".into()),
                        ));
                    }
                }
                out.push(String::new());
                out.push(paint_bold("Recent errors", TEXT));
                let errors = self
                    .overview
                    .get("errors")
                    .and_then(|v| v.as_arr())
                    .cloned()
                    .unwrap_or_default();
                if errors.is_empty() {
                    out.push(paint("None.", DIM));
                }
                for e in &errors {
                    let text = if e.as_obj().is_some() {
                        e.get("detail")
                            .or_else(|| e.get("message"))
                            .map(|v| v.display())
                            .unwrap_or_else(|| e.display())
                    } else {
                        e.display()
                    };
                    out.extend(wrap_text(
                        &room::sanitize(&text.chars().take(160).collect::<String>()),
                        inner,
                    ));
                }
            }
            "providers" => {
                out.push(kv("Provider", provider));
                out.push(kv("Model", model));
                out.push(kv(
                    "Listen",
                    cfg.get("listen")
                        .map(|v| v.fmt(""))
                        .unwrap_or_else(|| "—".into()),
                ));
                out.push(kv(
                    "Context window",
                    cfg.get("context_window")
                        .map(|v| v.fmt(""))
                        .unwrap_or_else(|| "—".into()),
                ));
                out.push(kv(
                    "Max retries",
                    format!(
                        "{}   {}  {}",
                        cfg.get("max_retries")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into()),
                        paint_bold("Per-key concurrency", TEXT),
                        cfg.get("max_concurrent_per_key")
                            .map(|v| v.fmt(""))
                            .unwrap_or_else(|| "—".into())
                    ),
                ));
                out.push(String::new());
                out.push(paint(
                    "Switch provider/model from the CLI:  atlas switch",
                    DIM,
                ));
            }
            "settings" => {
                if let Some(pairs) = cfg.as_obj() {
                    for (k, v) in pairs {
                        if k.to_lowercase().contains("key") && k != "requires_key" {
                            continue;
                        }
                        out.extend(wrap_text(&kv(k, room::sanitize(&v.display())), inner));
                    }
                }
                if out.is_empty() {
                    out.push(paint("No config returned.", DIM));
                }
                out.push(String::new());
                out.push(paint(
                    "Read-only in TUI v1 — edit in the web dashboard or .env, then restart.",
                    DIM,
                ));
            }
            _ => {
                out.push(kv(
                    "Signed in as",
                    if self.username.is_empty() {
                        "—".into()
                    } else {
                        self.username.clone()
                    },
                ));
                out.push(paint_bold("Recent audit", TEXT));
                let audit = self
                    .overview
                    .get("audit")
                    .and_then(|v| v.as_arr())
                    .cloned()
                    .unwrap_or_default();
                if audit.is_empty() {
                    out.push(paint("None.", DIM));
                }
                for a in &audit {
                    let text = if a.as_obj().is_some() {
                        a.get("action")
                            .map(|v| v.display())
                            .unwrap_or_else(|| a.display())
                    } else {
                        a.display()
                    };
                    out.extend(wrap_text(
                        &room::sanitize(&text.chars().take(140).collect::<String>()),
                        inner,
                    ));
                }
                out.push(String::new());
                out.push(paint(
                    "Local mode: shell access is the credential. Password / TOTP for the web dashboard live there.",
                    DIM,
                ));
            }
        }
        out
    }

    fn room_frame(&self, w: usize, h: usize) -> Frame {
        let narrow = w < 110;
        let inner = w.saturating_sub(2);
        let mut hits: Vec<Hit> = Vec::new();
        let mut rows: Vec<String> = Vec::new();

        // header (2 lines)
        let head = room::header_line(
            &self.room_detail,
            &self.overview,
            &self.rooms,
            self.room_id.as_deref(),
        );
        for l in head.lines() {
            rows.push(format!(" {l}"));
        }
        while rows.len() < 2 {
            rows.push(String::new());
        }

        // overlays: rooms list / board
        let mut overlay: Vec<String> = Vec::new();
        if self.show_rooms {
            for (i, r) in self.rooms.iter().take(10).enumerate() {
                let title = r
                    .get("title")
                    .or_else(|| r.get("id"))
                    .map(|v| v.display())
                    .unwrap_or_else(|| "untitled".into());
                let title: String = room::sanitize(&title).chars().take(34).collect();
                let y = rows.len() + overlay.len();
                hits.push(Hit {
                    x: 0,
                    y,
                    w,
                    h: 1,
                    action: HitAction::RoomItem(i),
                });
                if i == self.room_list_idx && self.focus == "room-list" {
                    overlay.push(format!(
                        "{}{} {}{}",
                        bg(BORDER),
                        fg(ACCENT2),
                        pad(&title, inner - 1),
                        RESET
                    ));
                } else {
                    overlay.push(format!(" {}", paint(&title, TEXT)));
                }
            }
            if overlay.is_empty() {
                overlay.push(paint(" No rooms yet — /new <title>", DIM));
            }
        }
        if self.show_board {
            overlay.push(format!(
                " {}  {}",
                paint_bold("Task board", ACCENT2),
                paint("(/board or Esc to close)", DIM)
            ));
            for l in room::render_board(&self.room_tasks).lines() {
                overlay.push(format!(" {l}"));
            }
        }

        // bottom chrome heights
        let approval_lines: Vec<String> = match &self.pending_approval {
            Some(a) => {
                let agent = a
                    .get("agent")
                    .map(|v| v.display())
                    .unwrap_or_else(|| "?".into());
                let (glyph, colour, name, _) = room::identity(&agent);
                let tool = a
                    .get("tool")
                    .or_else(|| a.get("action"))
                    .map(|v| v.display())
                    .unwrap_or_else(|| "an action".into());
                let mut v = vec![format!(
                    " {}  {} wants {}",
                    paint_bold("⚠ Approval", ACCENT),
                    paint(&format!("{glyph} {name}"), colour),
                    paint_bold(&room::sanitize(&tool), TEXT)
                )];
                if let Some(reason) = a.get("reason").and_then(|x| x.as_str()) {
                    v.push(format!(" {}", room::sanitize(reason)));
                }
                v.push(paint(
                    " [1] Allow  [2] Don't ask again  [3] Deny  (Enter = allow)",
                    DIM,
                ));
                v
            }
            None => Vec::new(),
        };
        let spinner = room::spinner_line(
            &self.members(),
            self.tick,
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0),
            self.queue.len(),
        );
        let spinner_lines: Vec<String> = if spinner.is_empty() {
            Vec::new()
        } else {
            spinner.lines().map(|l| format!(" {l}")).collect()
        };
        let cands = if self.focus == "room-input" {
            room::completions(&self.input)
        } else {
            Vec::new()
        };
        let completion_lines: Vec<String> = cands
            .iter()
            .enumerate()
            .take(8)
            .map(|(i, (value, desc))| {
                let text = format!(" {value}  {}", paint(desc, DIM));
                if i == self.completion_idx.min(cands.len().saturating_sub(1)) {
                    format!(
                        "{}{}{}{}",
                        bg(BORDER),
                        fg(ACCENT2),
                        pad(&text, inner),
                        RESET
                    )
                } else {
                    text
                }
            })
            .collect();

        // composer(3) + status(1) + approval buttons(1 if pending)
        let bottom_h = 3
            + 1
            + approval_lines.len()
            + spinner_lines.len()
            + completion_lines.len()
            + if self.pending_approval.is_some() {
                1
            } else {
                0
            };
        let timeline_h = h.saturating_sub(rows.len() + overlay.len() + bottom_h);

        // timeline
        let mut timeline: Vec<String> = Vec::new();
        let items: Vec<Value> = self
            .room_items
            .iter()
            .rev()
            .take(80)
            .rev()
            .cloned()
            .collect();
        let mut prev_author: Option<String> = None;
        for m in room::dedupe_messages(&items) {
            if m.as_obj().is_none() {
                continue;
            }
            if self.cleared_seq > 0.0 {
                if let Some(seq) = m.get("seq").and_then(|v| v.as_f64()) {
                    if seq <= self.cleared_seq {
                        continue;
                    }
                }
            }
            let rendered = room::render_message(&m, self.expanded);
            if rendered.trim().is_empty() {
                continue;
            }
            let author = ["author", "role", "agent"]
                .iter()
                .filter_map(|k| m.get(k).and_then(|v| v.as_str()))
                .next()
                .unwrap_or("")
                .to_lowercase();
            let kind = m.get("kind").and_then(|v| v.as_str()).unwrap_or("text");
            let mut rendered_lines: Vec<String> = rendered.lines().map(|l| l.to_string()).collect();
            if prev_author.as_deref() == Some(author.as_str())
                && matches!(kind, "text" | "tool_group" | "result" | "delegation")
            {
                if rendered_lines
                    .first()
                    .map(|l| !l.contains('│'))
                    .unwrap_or(false)
                {
                    rendered_lines.remove(0);
                }
            } else if prev_author.is_some() {
                timeline.push(String::new());
            }
            for l in rendered_lines {
                for wrapped in wrap_text(&l, inner) {
                    timeline.push(format!(" {wrapped}"));
                }
            }
            if !matches!(kind, "status" | "system_note") {
                prev_author = Some(author);
            }
        }
        for (i, text) in self.queue.iter().enumerate() {
            let _ = i;
            timeline.push(format!(
                " {}",
                paint(&format!("● queued: {}", room::sanitize(text)), DIM)
            ));
        }
        if !self.side_status.is_empty() && self.pane == "room" {
            for l in wrap_text(&self.side_status, inner) {
                timeline.push(format!(" {}", paint(&l, DIM)));
            }
        }
        let end = timeline.len().saturating_sub(self.room_scroll);
        let start = end.saturating_sub(timeline_h);
        let visible: Vec<String> = timeline[start.min(end)..end].to_vec();
        rows.extend(overlay);
        let pad_top = timeline_h.saturating_sub(visible.len());
        for _ in 0..pad_top {
            rows.push(String::new());
        }
        rows.extend(visible);

        // approval card + buttons
        rows.extend(approval_lines);
        if self.pending_approval.is_some() {
            let y = rows.len();
            let mut row = String::from(" ");
            let mut x = 1usize;
            for (label, decision, fid, primary) in [
                ("Allow once", "allow", "room-approve", true),
                ("Don't ask again", "always", "room-always", false),
                ("Deny", "deny", "room-deny", false),
                ("Stop all", "stop", "room-stop", false),
            ] {
                let btn = self.button(label, primary, self.focus == fid);
                let bw = visible_width(&btn);
                let action = if decision == "stop" {
                    HitAction::Approval("stop".into())
                } else {
                    HitAction::Approval(decision.into())
                };
                hits.push(Hit {
                    x,
                    y,
                    w: bw,
                    h: 1,
                    action,
                });
                row.push_str(&btn);
                row.push(' ');
                x += bw + 1;
            }
            rows.push(row);
        }
        rows.extend(spinner_lines);
        rows.extend(completion_lines);

        // composer between hairlines
        rows.push(paint(&"─".repeat(w), BORDER));
        let composer_y = rows.len();
        hits.push(Hit {
            x: 0,
            y: composer_y,
            w,
            h: 1,
            action: HitAction::Focus("room-input".into()),
        });
        let prompt = paint_bold(">", ACCENT);
        let shown_input = if self.input.is_empty() {
            paint("Message the room…", DIM)
        } else {
            room::sanitize(&self.input)
        };
        // horizontal scroll so cursor stays visible
        let avail = inner.saturating_sub(2);
        let cursor_chars = self.input[..self.input_cursor].chars().count();
        let shown = if visible_width(&shown_input) > avail && !self.input.is_empty() {
            let skip = cursor_chars.saturating_sub(avail);
            shown_input
                .chars()
                .skip(skip)
                .take(avail)
                .collect::<String>()
        } else {
            shown_input
        };
        rows.push(format!(" {prompt} {shown}"));
        let cursor = if self.focus == "room-input" {
            let cx = 3 + cursor_chars.min(avail);
            Some((cx.min(w - 1), composer_y))
        } else {
            None
        };
        rows.push(paint(&"─".repeat(w), BORDER));

        // status line
        let status = room::status_line(&self.room_detail, self.queue.len(), narrow);
        let suffix = if narrow {
            paint("  · / · @ · Esc", DIM)
        } else {
            paint("  · / commands · @ mentions · ? /help · Esc back", DIM)
        };
        let status_line = if status.is_empty() {
            paint(" / commands · @ mentions · Esc back", DIM)
        } else {
            format!(" {status}{suffix}")
        };
        rows.push(status_line);

        rows.truncate(h);
        while rows.len() < h {
            rows.push(String::new());
        }
        let lines = rows.iter().map(|r| self.cell(r, w, BG)).collect();
        Frame {
            lines,
            hits,
            cursor,
        }
    }

    /// Demo state for --dump-frame/--bench (no bridge needed).
    pub fn demo() -> App {
        let mut app = App::default();
        app.logged_in = true;
        app.loading = false;
        app.username = "local".into();
        app.overview = crate::json::parse(
            r#"{"live":{"reachable":true,"keys":{"healthy":3,"total":4,"cooling":1,"suspended":0}},
                "metrics":{"active_requests":1,"avg_latency_ms":900,"error_rate_pct":0.0,"session_requests":10,"session_failed":0},
                "runtime_provider":{"provider":"openrouter","model":"meta/muse-ember-1.1:free"},
                "config":{"listen":"127.0.0.1:8788"},"errors":[],"audit":[{"action":"login_success"}]}"#,
        )
        .unwrap();
        app.usage = crate::json::parse(
            r#"{"harnesses":[{"harness":"claude","sessions":3,"requests":9,"tokens":1000},{"harness":"hermes","sessions":1,"requests":2,"tokens":200}]}"#,
        )
        .unwrap();
        app.rooms = vec![crate::json::parse(r#"{"id":"r1","title":"room one"}"#).unwrap()];
        app.room_id = Some("r1".into());
        app.room_detail = crate::json::parse(
            r#"{"room":{"title":"room one","cwd":"/root"},"members":[{"agent":"claude","status":"working","elapsed_s":5}],"budget":{"steps":3,"soft_steps":12,"hard_steps":20}}"#,
        )
        .unwrap();
        app.room_items = (0..80)
            .map(|i| {
                crate::json::parse(&format!(
                    r#"{{"author":"{}","kind":"text","body":"message {i} with some **bold** and `code` to render","seq":{i},"ts":1700000000}}"#,
                    ["hermes", "claude", "codex", "dominic"][i % 4]
                ))
                .unwrap()
            })
            .collect();
        app
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::term::strip_ansi;

    fn logged_in_app() -> App {
        let mut app = App::default();
        app.on_response(
            "auth",
            Ok(crate::json::parse(r#"{"ok":true,"username":"local"}"#).unwrap()),
        );
        app
    }

    #[test]
    fn nav_mirrors_web_grouping() {
        let groups: Vec<&str> = NAV.iter().map(|(g, _)| *g).collect();
        assert_eq!(
            groups,
            vec![
                "INFRASTRUCTURE",
                "WORKSPACE",
                "CONFIGURATION",
                "OBSERVABILITY",
                "ACCOUNT"
            ]
        );
        assert_eq!(
            PANE_ORDER,
            [
                "overview",
                "chat",
                "room",
                "providers",
                "settings",
                "monitoring",
                "security"
            ]
        );
        assert_eq!(bar(1.0, 2.0, 18).len(), 18);
    }

    #[test]
    fn arrow_enter_only_flow() {
        let mut app = logged_in_app();
        assert_eq!(app.focus, "nav");
        app.handle_key(Key::Down);
        app.handle_key(Key::Enter);
        assert_eq!(app.pane, "chat");
        assert_eq!(app.focus, "chat-new");
        app.handle_key(Key::Down);
        assert_eq!(app.focus, "chat-resume");
        app.handle_key(Key::Up);
        app.handle_key(Key::Up);
        assert_eq!(app.focus, "harness-claude");
        app.handle_key(Key::Right);
        app.handle_key(Key::Enter);
        assert_eq!(app.harness, 1); // codex
        app.handle_key(Key::Esc);
        assert_eq!(app.focus, "nav");
        app.handle_key(Key::Down);
        app.handle_key(Key::Enter);
        assert_eq!(app.pane, "room");
        assert_eq!(app.focus, "room-input");
        // need a room + idle members to post
        app.room_id = Some("r1".into());
        app.handle_key(Key::Char('y'));
        app.handle_key(Key::Char('o'));
        let effects = app.handle_key(Key::Enter);
        assert!(matches!(&effects[0], Effect::Call { method, .. } if method == "room_post"));
        app.handle_key(Key::Esc);
        assert_eq!(app.focus, "nav");
        for _ in 0..3 {
            app.handle_key(Key::Down);
        }
        app.handle_key(Key::Enter);
        assert_eq!(app.pane, "monitoring");
        assert_eq!(app.focus, "mon-table");
        app.handle_key(Key::Right);
        assert_eq!(app.focus, "mon-logs");
        app.handle_key(Key::Backspace);
        assert_eq!(app.focus, "nav");
    }

    #[test]
    fn key_matrix_every_pane_no_crash() {
        let mut app = logged_in_app();
        app.room_id = Some("r1".into());
        for pane in PANE_ORDER {
            app.go(pane);
            for key in [
                Key::Up,
                Key::Down,
                Key::Left,
                Key::Right,
                Key::Enter,
                Key::Esc,
                Key::Backspace,
                Key::Tab,
                Key::PageUp,
                Key::PageDown,
            ] {
                app.handle_key(key);
                let frame = app.frame(140, 42);
                assert_eq!(frame.lines.len(), 42);
            }
            // focus stolen to nothing (tap): arrows recover
            app.focus = String::new();
            app.handle_key(Key::Down);
            app.handle_key(Key::Enter);
            assert!(!app.focus.is_empty(), "{pane}");
        }
    }

    #[test]
    fn launch_and_approval_effects() {
        let mut app = logged_in_app();
        app.go("chat");
        let effects = app.handle_key(Key::Enter); // New session
        match &effects[0] {
            Effect::Call { method, args, .. } => {
                assert_eq!(method, "launch_spec");
                assert_eq!(args.get("harness").unwrap().as_str(), Some("claude"));
                assert_eq!(args.get("mode").unwrap().as_str(), Some("new"));
            }
            other => panic!("expected launch call, got {other:?}"),
        }
        app.on_launched(true, "Back from Claude".into());
        assert_eq!(app.focus, "chat-new");

        // approval card: digit keys + tap
        app.go("room");
        app.room_id = Some("r1".into());
        app.on_response(
            "room_load",
            Ok(crate::json::parse(
                r#"{"timeline":{"items":[]},"tasks":{},"detail":{"room":{"title":"r"},"members":[],"budget":{}},
                    "approvals":{"approvals":[{"id":"a1","agent":"claude","tool":"bash","status":"pending","reason":"run tests"}]}}"#,
            )
            .unwrap()),
        );
        assert!(app.pending_approval.is_some());
        assert_eq!(app.focus, "room-approve");
        let frame = app.frame(140, 42);
        let text = frame
            .lines
            .iter()
            .map(|l| strip_ansi(l))
            .collect::<Vec<_>>()
            .join("\n");
        assert!(text.contains("Approval") && text.contains("Allow once"));
        let effects = app.handle_key(Key::Char('2'));
        match &effects[0] {
            Effect::Call { method, args, .. } => {
                assert_eq!(method, "room_approval");
                assert_eq!(args.get("decision").unwrap().as_str(), Some("always"));
            }
            other => panic!("expected approval call, got {other:?}"),
        }
    }

    #[test]
    fn room_queue_slash_completion() {
        let mut app = logged_in_app();
        app.go("room");
        app.room_id = Some("r1".into());
        app.room_detail = crate::json::parse(
            r#"{"room":{"title":"r"},"members":[{"agent":"claude","status":"working"}],"budget":{}}"#,
        )
        .unwrap();
        for c in "later please".chars() {
            app.handle_key(Key::Char(c));
        }
        let effects = app.handle_key(Key::Enter);
        assert!(effects.is_empty());
        assert_eq!(app.queue, vec!["later please".to_string()]);
        // Up recalls queued message
        app.handle_key(Key::Up);
        assert_eq!(app.input, "later please");
        app.input.clear();
        app.input_cursor = 0;
        // @ completion: Enter completes, does not send
        for c in "@cl".chars() {
            app.handle_key(Key::Char(c));
        }
        let effects = app.handle_key(Key::Enter);
        assert!(effects.is_empty());
        assert!(app.input.starts_with("@claude"));
        // slash /stop
        app.input = "/stop".into();
        app.input_cursor = 5;
        let effects = app.handle_key(Key::Enter);
        assert!(matches!(&effects[0], Effect::Call { method, .. } if method == "room_stop_all"));
    }

    #[test]
    fn frames_render_all_panes_and_narrow_room() {
        let mut app = App::demo();
        for pane in PANE_ORDER {
            app.go(pane);
            let frame = app.frame(140, 42);
            assert_eq!(frame.lines.len(), 42);
            let text = frame
                .lines
                .iter()
                .map(|l| strip_ansi(l))
                .collect::<Vec<_>>()
                .join("\n");
            assert!(
                text.contains("ATLAS") || text.contains("Atlas Room"),
                "{pane}"
            );
        }
        app.go("room");
        let frame = app.frame(80, 40);
        let text = frame
            .lines
            .iter()
            .map(|l| strip_ansi(l))
            .collect::<Vec<_>>()
            .join("\n");
        assert!(text.contains("Atlas Room"));
        assert!(!text.contains("INFRASTRUCTURE")); // full-screen, no sidebar
        assert!(frame.lines.iter().all(|l| visible_width(l) <= 80));
        // mouse: click Multi-Chat in sidebar
        app.go("overview");
        app.focus = "nav".into();
        let frame = app.frame(140, 42);
        let hit = frame
            .hits
            .iter()
            .find(|h| matches!(&h.action, HitAction::Nav(p) if p == "room"))
            .unwrap()
            .clone();
        app.handle_mouse(hit.x + 2, hit.y, 0, true, &frame.hits);
        assert_eq!(app.pane, "room");
    }
}
