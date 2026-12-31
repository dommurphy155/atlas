//! Atlas voice sidecar: stdlib-only TCP helper for audio framing.
//!
//! This is phase 1 of the selective Rust sidecar plan (rust/README.md).
//! It is NOT in the live call path yet: the Python client
//! (`dashboard/api/services/atlas/rust_sidecar.py`) is feature-flagged
//! off by default (`ATLAS_RUST_VOICE_SIDECAR=1` to enable) and falls
//! back to an identical Python implementation on any failure here.
//!
//! Protocol (line-based TCP, one request per connection):
//!   HEALTH\n                  -> "OK atlas-voice-sidecar 0.1\n"
//!   AUDIO <n>\n + n i16 LE    -> "AUDIO frames=F speech=S mean_rms=R\n"
//!     samples (48 kHz stereo)    F = 20 ms frames of 16 kHz mono,
//!                                S = frames with RMS > 500 (VAD),
//!                                R = mean frame RMS, 1 decimal.
//!   anything else             -> "ERR unknown\n"
//!
//! The downmix must match the Python reference bit-for-bit on the
//! integer path: take every 3rd stereo frame, mono = floor((l+r)/2)
//! (`div_euclid`, matching Python `//` for negative sums too).

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};

/// 2 minutes of 48 kHz stereo. Anything larger is rejected so a bad
/// client cannot make the sidecar allocate unbounded memory; the
/// Python client treats the error as "fall back to Python".
const MAX_SAMPLES: usize = 48_000 * 2 * 120;
const FRAME_SAMPLES: usize = 320; // 20 ms at 16 kHz
const SPEECH_RMS: f64 = 500.0;

/// Summarise 48 kHz stereo i16 samples as 16 kHz mono frames.
/// Returns (frames, speech_frames, mean_rms).
fn summarize(samples: &[i16]) -> (usize, usize, f64) {
    let mut frames = 0usize;
    let mut speech = 0usize;
    let mut acc = 0f64;
    let mut mono: Vec<i16> = Vec::with_capacity(samples.len() / 6 + 1);
    let mut i = 0;
    while i + 1 < samples.len() {
        let sum = samples[i] as i32 + samples[i + 1] as i32;
        mono.push(sum.div_euclid(2) as i16);
        i += 6; // 3 stereo frames = 48 kHz -> 16 kHz
    }
    for frame in mono.chunks(FRAME_SAMPLES) {
        if frame.is_empty() {
            continue;
        }
        let rms = (frame
            .iter()
            .map(|&x| (x as f64) * (x as f64))
            .sum::<f64>()
            / frame.len() as f64)
            .sqrt();
        acc += rms;
        frames += 1;
        if rms > SPEECH_RMS {
            speech += 1;
        }
    }
    let mean = if frames > 0 {
        acc / frames as f64
    } else {
        0.0
    };
    (frames, speech, mean)
}

fn handle(mut stream: TcpStream) {
    let Ok(clone) = stream.try_clone() else {
        return;
    };
    let mut reader = BufReader::new(clone);
    let mut line = String::new();
    if reader.read_line(&mut line).is_err() || line.len() > 128 {
        return;
    }
    let parts: Vec<&str> = line.split_whitespace().collect();
    match parts.first().copied() {
        Some("HEALTH") => {
            let _ = stream.write_all(b"OK atlas-voice-sidecar 0.1\n");
        }
        Some("AUDIO") => {
            let n: usize = parts
                .get(1)
                .and_then(|x| x.parse().ok())
                .unwrap_or(0);
            if n > MAX_SAMPLES {
                let _ = stream.write_all(b"ERR too_large\n");
                return;
            }
            let mut buf = vec![0u8; n * 2];
            if reader.read_exact(&mut buf).is_err() {
                return;
            }
            let samples: Vec<i16> = buf
                .chunks_exact(2)
                .map(|c| i16::from_le_bytes([c[0], c[1]]))
                .collect();
            let (frames, speech, mean) = summarize(&samples);
            let _ = stream.write_all(
                format!("AUDIO frames={frames} speech={speech} mean_rms={mean:.1}\n")
                    .as_bytes(),
            );
        }
        _ => {
            let _ = stream.write_all(b"ERR unknown\n");
        }
    }
}

fn main() {
    let addr = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "127.0.0.1:8799".to_string());
    let listener = TcpListener::bind(&addr).expect("bind atlas-voice-sidecar");
    eprintln!("atlas-voice-sidecar listening {addr}");
    for stream in listener.incoming() {
        if let Ok(stream) = stream {
            std::thread::spawn(move || handle(stream));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::summarize;

    #[test]
    fn silence_and_empty() {
        assert_eq!(summarize(&[]), (0, 0, 0.0));
        // 9600 stereo frames of silence -> 3200 mono -> 10 frames.
        assert_eq!(summarize(&vec![0i16; 19_200]), (10, 0, 0.0));
    }

    #[test]
    fn constant_speech() {
        // Constant 1000 on both channels: mono 1000, RMS 1000 > 500.
        assert_eq!(summarize(&vec![1000i16; 19_200]), (10, 10, 1000.0));
    }

    #[test]
    fn negative_odd_sum_floors_like_python() {
        // (-1 + 0) // 2 == -1 in Python; div_euclid must agree.
        // One mono sample of -1 -> 1 frame, RMS 1, not speech.
        assert_eq!(summarize(&[-1, 0]), (1, 0, 1.0));
    }
}
