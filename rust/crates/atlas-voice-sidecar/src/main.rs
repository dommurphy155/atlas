//! Atlas voice sidecar: stdlib-only TCP helper for audio framing
//! and conditioning.
//!
//! This is the voice phase of the selective Rust sidecar plan
//! (rust/README.md). The Python client
//! (`dashboard/api/services/atlas/rust_sidecar.py`) is feature-flagged
//! off by default (`ATLAS_RUST_VOICE_SIDECAR=1` to enable) and falls
//! back to the identical Python implementation on any failure here.
//! `voice.py` delegates conditioning to that client, so flag-off and
//! fallback behaviour are exactly the pre-Rust behaviour.
//!
//! Protocol (line-based TCP, one request per connection):
//!   HEALTH\n                  -> "OK atlas-voice-sidecar 0.2\n"
//!   AUDIO <n>\n + n i16 LE    -> "AUDIO frames=F speech=S mean_rms=R\n"
//!     samples (48 kHz stereo)    F = 20 ms frames of 16 kHz mono,
//!                                S = frames with RMS > 500 (VAD),
//!                                R = mean frame RMS, 1 decimal.
//!   CONDITION <n>\n + n f32   -> "CONDITION <m>\n" + m f32 LE
//!     LE samples (16 kHz mono)   m = n + 8000. This is the
//!                                `voice.py` conditioning algorithm:
//!                                DC removal, 250 ms silence pads,
//!                                FFT highpass with a 50-90 Hz ramp,
//!                                then clipping attenuation / quiet
//!                                peak normalisation with capped gain.
//!   anything else             -> "ERR unknown\n"
//!
//! The AUDIO downmix must match the Python reference bit-for-bit on
//! the integer path: take every 3rd stereo frame, mono =
//! floor((l+r)/2) (`div_euclid`, matching Python `//` for negative
//! sums too). CONDITION uses an f64 FFT (mixed-radix for smooth
//! lengths, Bluestein for arbitrary lengths, radix-2 for powers of
//! two) and returns f32 samples; it
//! matches the NumPy f32 FFT reference to float32 rounding error,
//! which the Python parity fuzz asserts explicitly.

use std::f64::consts::PI;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::ops::{Add, Mul, Sub};
use std::sync::Mutex;

/// 2 minutes of 48 kHz stereo. Anything larger is rejected so a bad
/// client cannot make the sidecar allocate unbounded memory; the
/// Python client treats the error as "fall back to Python".
const MAX_SAMPLES: usize = 48_000 * 2 * 120;
/// 60 seconds of 16 kHz mono conditioning input. Longer audio uses
/// the Python reference (identical API, automatic fallback) rather
/// than making this helper allocate FFT buffers without bound.
const MAX_CONDITION_SAMPLES: usize = 16_000 * 60;
const FRAME_SAMPLES: usize = 320; // 20 ms at 16 kHz
const SPEECH_RMS: f64 = 500.0;
const SAMPLE_RATE: f64 = 16_000.0;
const PAD_SAMPLES: usize = 4_000; // 250 ms at 16 kHz, each end

/// Conditioning is the only expensive operation here. Serialise it
/// so concurrent partial/final STT passes cannot multiply FFT memory
/// and CPU use; queued callers time out into the Python fallback if
/// this ever becomes a bottleneck.
static CONDITION_LOCK: Mutex<()> = Mutex::new(());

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
        let rms = (frame.iter().map(|&x| (x as f64) * (x as f64)).sum::<f64>()
            / frame.len() as f64)
            .sqrt();
        acc += rms;
        frames += 1;
        if rms > SPEECH_RMS {
            speech += 1;
        }
    }
    let mean = if frames > 0 { acc / frames as f64 } else { 0.0 };
    (frames, speech, mean)
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Complex {
    re: f64,
    im: f64,
}

impl Complex {
    fn new(re: f64, im: f64) -> Self {
        Self { re, im }
    }

    fn conj(self) -> Self {
        Self::new(self.re, -self.im)
    }

    fn exp_i(angle: f64) -> Self {
        Self::new(angle.cos(), angle.sin())
    }

    fn scale(self, factor: f64) -> Self {
        Self::new(self.re * factor, self.im * factor)
    }
}

impl Add for Complex {
    type Output = Self;

    fn add(self, rhs: Self) -> Self {
        Self::new(self.re + rhs.re, self.im + rhs.im)
    }
}

impl Sub for Complex {
    type Output = Self;

    fn sub(self, rhs: Self) -> Self {
        Self::new(self.re - rhs.re, self.im - rhs.im)
    }
}

impl Mul for Complex {
    type Output = Self;

    fn mul(self, rhs: Self) -> Self {
        Self::new(
            self.re * rhs.re - self.im * rhs.im,
            self.re * rhs.im + self.im * rhs.re,
        )
    }
}

/// Iterative radix-2 FFT. `values.len()` must be a power of two.
fn fft_radix2(values: &mut [Complex], invert: bool) {
    let n = values.len();
    debug_assert!(n.is_power_of_two());
    if n <= 1 {
        return;
    }

    // Bit-reversal permutation.
    let mut j = 0usize;
    for i in 1..n {
        let mut bit = n >> 1;
        while j & bit != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if i < j {
            values.swap(i, j);
        }
    }

    let mut len = 2usize;
    while len <= n {
        let angle = 2.0 * PI / len as f64 * if invert { 1.0 } else { -1.0 };
        let wlen = Complex::exp_i(angle);
        for chunk in values.chunks_exact_mut(len) {
            let mut w = Complex::new(1.0, 0.0);
            for k in 0..len / 2 {
                let u = chunk[k];
                let v = chunk[k + len / 2] * w;
                chunk[k] = u + v;
                chunk[k + len / 2] = u - v;
                w = w * wlen;
            }
        }
        len <<= 1;
    }

    if invert {
        let scale = 1.0 / n as f64;
        for value in values.iter_mut() {
            *value = value.scale(scale);
        }
    }
}

/// Bluestein chirp factor exp(-i*pi*i^2/n), with the phase reduced
/// modulo 2n so large sample counts do not lose precision in the
/// trigonometric argument.
fn chirp(i: usize, n: usize) -> Complex {
    let phase = ((i as u128 * i as u128) % (2 * n as u128)) as f64;
    Complex::exp_i(-PI * phase / n as f64)
}

/// True when every prime factor of `n` is at most 13. Many real
/// conditioning lengths (whole/partial seconds of 16 kHz audio plus
/// the 8000-sample pads) are smooth; Bluestein below covers the rest.
fn is_smooth(mut n: usize) -> bool {
    for p in [2usize, 3, 5, 7, 11, 13] {
        while n % p == 0 {
            n /= p;
        }
    }
    n == 1
}

/// Mixed-radix Cooley-Tukey FFT for smooth lengths, iterative and
/// in-place apart from the initial digit-reversal permutation. This
/// is the fast path: a Bluestein convolution over a power-of-two
/// size is an order of magnitude slower than NumPy's pocketfft at
/// smooth voice lengths (24000 = 2^6*3*5^3 for one second plus
/// pads), while splitting the length directly is competitive.
/// Each stage combines p subtransforms of size m into size m*p:
/// X[k + t*m] = sum_j W_p^(j*t) * W_(m*p)^(j*k) * F_j[k].
fn fft_smooth(input: &[Complex]) -> Vec<Complex> {
    let n = input.len();
    if n == 1 {
        return input.to_vec();
    }
    let mut factors = Vec::new();
    let mut rest = n;
    for p in [2usize, 3, 5, 7, 11, 13] {
        while rest % p == 0 {
            factors.push(p);
            rest /= p;
        }
    }
    debug_assert_eq!(rest, 1);

    // Digit reversal: digits of the index in the reversed factor
    // radices, read back in reverse order.
    let radices: Vec<usize> = factors.iter().rev().copied().collect();
    let mut values = vec![Complex::default(); n];
    for (i, &sample) in input.iter().enumerate() {
        let mut t = i;
        let mut digits = [0usize; 32];
        for (slot, &r) in digits.iter_mut().zip(&radices) {
            *slot = t % r;
            t /= r;
        }
        let mut rev = 0usize;
        let mut place = 1usize;
        for idx in (0..radices.len()).rev() {
            rev += digits[idx] * place;
            place *= radices[idx];
        }
        values[rev] = sample;
    }

    let mut m = 1usize;
    for &p in &factors {
        let size = m * p;
        // Twiddles W_size^(j*k) for j in 0..p, k in 0..m, built by
        // repeated multiplication (one trig call per j, not per k).
        let mut twiddles = vec![Complex::new(1.0, 0.0); p * m];
        for j in 1..p {
            let step = Complex::exp_i(-2.0 * PI * j as f64 / size as f64);
            let mut cur = Complex::new(1.0, 0.0);
            for k in 0..m {
                twiddles[j * m + k] = cur;
                cur = cur * step;
            }
        }
        // The p-point DFT matrix W_p^(j*t).
        let mut dft = vec![Complex::default(); p * p];
        for t in 0..p {
            for j in 0..p {
                dft[t * p + j] = Complex::exp_i(-2.0 * PI * (j * t) as f64 / p as f64);
            }
        }
        for base in (0..n).step_by(size) {
            for k in 0..m {
                let mut vals = [Complex::default(); 13];
                for j in 0..p {
                    vals[j] = values[base + j * m + k] * twiddles[j * m + k];
                }
                let mut out = [Complex::default(); 13];
                if p == 2 {
                    out[0] = vals[0] + vals[1];
                    out[1] = vals[0] - vals[1];
                } else {
                    for t in 0..p {
                        let mut sum = Complex::default();
                        for j in 0..p {
                            sum = sum + vals[j] * dft[t * p + j];
                        }
                        out[t] = sum;
                    }
                }
                for t in 0..p {
                    values[base + k + t * m] = out[t];
                }
            }
        }
        m = size;
    }
    values
}

/// FFT for arbitrary lengths. The inverse is the conjugate of the
/// forward transform of the conjugate input, scaled by 1/n.
fn fft_any(input: &[Complex], invert: bool) -> Vec<Complex> {
    let n = input.len();
    if n == 0 {
        return Vec::new();
    }
    if invert {
        let conjugated: Vec<Complex> = input.iter().map(|x| x.conj()).collect();
        return fft_any(&conjugated, false)
            .into_iter()
            .map(|x| x.conj().scale(1.0 / n as f64))
            .collect();
    }
    if n.is_power_of_two() {
        let mut values = input.to_vec();
        fft_radix2(&mut values, false);
        return values;
    }
    if is_smooth(n) {
        return fft_smooth(input);
    }

    // Bluestein: rewrite the DFT as a convolution evaluated with a
    // power-of-two FFT. b is laid out for circular convolution:
    // b[i] and b[size-i] both hold conj(chirp(i)).
    let size = (2 * n - 1).next_power_of_two();
    // Chirps are used three times (input, convolution kernel,
    // output); compute the trigonometric values once.
    let chirps: Vec<Complex> = (0..n).map(|i| chirp(i, n)).collect();
    let mut a = vec![Complex::default(); size];
    for (i, &sample) in input.iter().enumerate() {
        a[i] = sample * chirps[i];
    }
    let mut b = vec![Complex::default(); size];
    b[0] = Complex::new(1.0, 0.0);
    for i in 1..n {
        let value = chirps[i].conj();
        b[i] = value;
        b[size - i] = value;
    }
    fft_radix2(&mut a, false);
    fft_radix2(&mut b, false);
    for i in 0..size {
        a[i] = a[i] * b[i];
    }
    fft_radix2(&mut a, true);
    (0..n).map(|i| a[i] * chirps[i]).collect()
}

/// Pairwise f64 summation, mirroring the accuracy (not the exact
/// blocking) of NumPy's mean over f32 samples.
fn pairwise_sum(samples: &[f32]) -> f64 {
    if samples.len() <= 128 {
        return samples.iter().map(|&x| x as f64).sum();
    }
    let mid = samples.len() / 2;
    pairwise_sum(&samples[..mid]) + pairwise_sum(&samples[mid..])
}

/// The `voice.py::_condition_audio_python` algorithm, in Rust.
/// Input is finite 16 kHz mono; output is input length + 8000.
fn condition(samples: &[f32]) -> Vec<f32> {
    if samples.is_empty() {
        return Vec::new();
    }
    let mean = pairwise_sum(samples) / samples.len() as f64;
    let total = samples.len() + 2 * PAD_SAMPLES;

    // Pad first so the FFT highpass wraps silence into silence (no
    // edge transient), exactly as the Python reference does.
    let mut input = vec![Complex::default(); total];
    for (i, &sample) in samples.iter().enumerate() {
        let centered = (sample as f64 - mean) as f32;
        input[PAD_SAMPLES + i] = Complex::new(centered as f64, 0.0);
    }

    let mut spectrum = fft_any(&input, false);
    for (k, bin) in spectrum.iter_mut().enumerate() {
        // Full-FFT bin k mirrors bin total-k; the Python reference
        // filters the rFFT half with this same 50-90 Hz ramp.
        let folded = k.min(total - k) as f64;
        let freq = folded * SAMPLE_RATE / total as f64;
        let gain = ((freq - 50.0) / 40.0).clamp(0.0, 1.0);
        *bin = bin.scale(gain);
    }
    let filtered = fft_any(&spectrum, true);
    let mut output: Vec<f32> = filtered.iter().map(|x| x.re as f32).collect();

    let peak = output.iter().fold(0f32, |acc, &x| acc.max(x.abs()));
    let gain = if peak > 0.95 {
        Some(0.95 / peak as f64)
    } else if peak > 0.0015 && peak < 0.45 {
        Some((0.9 / peak as f64).min(40.0))
    } else {
        None
    };
    if let Some(gain) = gain {
        for sample in output.iter_mut() {
            *sample = (*sample as f64 * gain) as f32;
        }
    }
    output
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
            let _ = stream.write_all(b"OK atlas-voice-sidecar 0.2\n");
        }
        Some("AUDIO") => {
            let n: usize = parts.get(1).and_then(|x| x.parse().ok()).unwrap_or(0);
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
                format!("AUDIO frames={frames} speech={speech} mean_rms={mean:.1}\n").as_bytes(),
            );
        }
        Some("CONDITION") => {
            let n: usize = parts.get(1).and_then(|x| x.parse().ok()).unwrap_or(0);
            if n == 0 || n > MAX_CONDITION_SAMPLES {
                let _ = stream.write_all(b"ERR too_large\n");
                return;
            }
            let mut buf = vec![0u8; n * 4];
            if reader.read_exact(&mut buf).is_err() {
                return;
            }
            let samples: Vec<f32> = buf
                .chunks_exact(4)
                .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
                .collect();
            if samples.iter().any(|x| !x.is_finite()) {
                let _ = stream.write_all(b"ERR non_finite\n");
                return;
            }
            let output = {
                let _guard = CONDITION_LOCK
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                condition(&samples)
            };
            let mut reply = format!("CONDITION {}\n", output.len()).into_bytes();
            reply.reserve(output.len() * 4);
            for sample in output {
                reply.extend_from_slice(&sample.to_le_bytes());
            }
            let _ = stream.write_all(&reply);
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
    use super::{condition, fft_any, summarize, Complex, PAD_SAMPLES};

    /// Deterministic LCG so the "random" cases are reproducible
    /// without a rand dependency (stdlib-only crate).
    fn lcg_samples(n: usize, seed: u64, lo: f32, hi: f32) -> Vec<f32> {
        let mut state = seed;
        (0..n)
            .map(|_| {
                state = state
                    .wrapping_mul(6364136223846793005)
                    .wrapping_add(1442695040888963407);
                let unit = ((state >> 40) as f64) / ((1u64 << 24) as f64);
                (lo as f64 + unit * (hi as f64 - lo as f64)) as f32
            })
            .collect()
    }

    fn peak(samples: &[f32]) -> f32 {
        samples.iter().fold(0f32, |acc, &x| acc.max(x.abs()))
    }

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

    #[test]
    fn clipping_and_negative_extremes() {
        // Full-scale positive on both channels stays full-scale.
        assert_eq!(
            summarize(&vec![i16::MAX; 19_200]),
            (10, 10, i16::MAX as f64)
        );
        // Full-scale negative on both channels: RMS is positive.
        assert_eq!(summarize(&vec![i16::MIN; 19_200]), (10, 10, 32768.0));
        // Opposite rails floor to -1: (32767 + -32768) // 2 == -1.
        let mut rails = Vec::new();
        for _ in 0..9600 {
            rails.extend_from_slice(&[i16::MAX, i16::MIN]);
        }
        assert_eq!(summarize(&rails), (10, 0, 1.0));
    }

    #[test]
    fn fft_any_matches_naive_dft_for_odd_lengths() {
        for n in [
            1usize, 2, 3, 5, 11, 12, 13, 17, 22, 26, 30, 49, 60, 64, 100, 121,
        ] {
            let input: Vec<Complex> = lcg_samples(n, 0x5eed + n as u64, -1.0, 1.0)
                .into_iter()
                .enumerate()
                .map(|(i, x)| Complex::new(x as f64, (i as f64 - n as f64 / 2.0) / n as f64))
                .collect();
            let got = fft_any(&input, false);
            for (k, value) in got.iter().enumerate() {
                let mut expected = Complex::default();
                for (j, sample) in input.iter().enumerate() {
                    let angle = -2.0 * std::f64::consts::PI * (j * k) as f64 / n as f64;
                    expected = expected + *sample * Complex::exp_i(angle);
                }
                assert!(
                    (value.re - expected.re).abs() < 1e-9 && (value.im - expected.im).abs() < 1e-9,
                    "n={n} k={k}: got {value:?}, expected {expected:?}"
                );
            }
            // Round-trip returns the input.
            let back = fft_any(&got, true);
            for (value, expected) in back.iter().zip(&input) {
                assert!((value.re - expected.re).abs() < 1e-9);
                assert!((value.im - expected.im).abs() < 1e-9);
            }
        }
    }

    #[test]
    fn condition_silence_and_dc_are_exact_zero() {
        let silence = condition(&vec![0f32; 16_000]);
        assert_eq!(silence.len(), 16_000 + 2 * PAD_SAMPLES);
        assert!(silence.iter().all(|&x| x == 0.0));
        // Constant negative DC is removed by the mean subtraction.
        let dc = condition(&vec![-0.5f32; 16_000]);
        assert!(dc.iter().all(|&x| x == 0.0));
    }

    #[test]
    fn condition_quiet_normalised_and_clipping_attenuated() {
        let sine = |amplitude: f32| -> Vec<f32> {
            (0..16_000)
                .map(|i| {
                    amplitude
                        * (2.0 * std::f64::consts::PI * 200.0 * i as f64 / 16_000.0).sin() as f32
                })
                .collect()
        };
        let quiet = condition(&sine(0.02));
        assert!(peak(&quiet) > 0.5, "quiet peak {}", peak(&quiet));
        let loud = condition(&sine(1.4));
        assert!(peak(&loud) <= 0.951, "loud peak {}", peak(&loud));
        let normal = condition(&sine(0.6));
        assert!(peak(&normal) > 0.5 && peak(&normal) < 0.7);
    }

    #[test]
    fn condition_negative_and_random_are_finite_and_bounded() {
        for (seed, lo, hi) in [
            (11u64, -1.0f32, -0.05f32), // negative-heavy
            (22, -1.0, 1.0),            // full-range random
            (33, -0.01, 0.01),          // quiet random (gain capped)
            (44, -2.0, 2.0),            // clipping random
        ] {
            let samples = lcg_samples(16_001, seed, lo, hi);
            let out = condition(&samples);
            assert_eq!(out.len(), samples.len() + 2 * PAD_SAMPLES);
            assert!(out.iter().all(|x| x.is_finite()));
            assert!(peak(&out) <= 0.951, "peak {}", peak(&out));
            // Deterministic: same input, same output, bit-for-bit.
            assert_eq!(out, condition(&samples));
        }
    }
}
