//! Atlas voice sidecar: stdlib-only TCP helper for audio framing
//! and conditioning.
//!
//! This is the voice phase of the selective Rust sidecar plan
//! (rust/README.md). The Python client
//! (`dashboard/api/services/atlas/rust_sidecar.py`) always attempts
//! this sidecar — auto-spawning it when nothing is listening — and
//! falls back to the identical Python implementation only when the
//! binary is missing/failing or declines the input. `voice.py`
//! delegates conditioning to that client, so fallback behaviour is
//! exactly the pre-Rust behaviour.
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
//! sums too). CONDITION uses a fast f32 FFT (real-input packing
//! into a half-size mixed-radix/Bluestein transform, rewriting
//! only the sub-90 Hz bins whose gain is not 1; full complex f32
//! FFT for odd padded lengths) with the original f64 FFT kept as
//! reference and as the path for extreme amplitudes. It returns
//! f32 samples matching the NumPy f32 FFT reference to float32
//! rounding error, which the Python parity fuzz asserts
//! explicitly at atol 2e-6.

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

// ---------------------------------------------------------------------------
// Fast f32 FFT path for conditioning.
//
// The f64 FFT above is the reference/fallback. Conditioning only
// needs a real-input highpass whose gain differs from 1 below
// 90 Hz, so the fast path:
//   * packs even/odd samples into one half-size complex FFT
//     (real-input packing), then rewrites only the low bins whose
//     gain is not 1 (plus their mirror bins) before the inverse
//     half-size FFT -- the other ~97.75% of bins pass through
//     untouched;
//   * runs f32 (NumPy's rFFT on f32 input is also single
//     precision; measured parity vs the f64 reference stays well
//     inside the 2e-6 fuzz tolerance -- see the unit tests);
//   * uses split real/imaginary buffers, specialised radix-2/3/4/5
//     butterflies (symmetry-reduced generic butterflies for
//     7/11/13), precomputed per-stage twiddle tables, and an
//     incremental digit-reversal permutation (no per-sample
//     division, no per-stage allocation).
// Extreme amplitudes (>64 after DC removal, far beyond clipping)
// stay on the f64 path so overflow behaviour there is unchanged.
// ---------------------------------------------------------------------------

struct Stage32 {
    p: usize,
    l: usize,
    /// Twiddles W_{p*l}^{j*k} for j in 1..p, k in 0..l, split
    /// real/imaginary and laid out as tw_*[(j-1)*l + k] so the
    /// AVX kernels can load them contiguously.
    tw_re: Vec<f32>,
    tw_im: Vec<f32>,
}

struct Plan32 {
    n: usize,
    rev: Vec<u32>,
    stages: Vec<Stage32>,
}

/// Factor `n` for the mixed-radix FFT, largest radix first so the
/// expensive butterflies run while subtransforms are small and
/// cache-resident, leaving cheap radix-4/2 stages for the large
/// strides. Pairs of 2s become radix-4. `None` if a prime factor
/// above 13 remains (Bluestein territory).
fn factors32(mut n: usize) -> Option<Vec<usize>> {
    let mut counts = [0usize; 14];
    for p in [2usize, 3, 5, 7, 11, 13] {
        while n % p == 0 {
            counts[p] += 1;
            n /= p;
        }
    }
    if n != 1 {
        return None;
    }
    let mut factors = Vec::new();
    for p in [13usize, 11, 7, 5, 3] {
        factors.extend(std::iter::repeat(p).take(counts[p]));
    }
    factors.extend(std::iter::repeat(4).take(counts[2] / 2));
    if counts[2] % 2 == 1 {
        factors.push(2);
    }
    Some(factors)
}

fn plan32(n: usize) -> Option<Plan32> {
    let factors = factors32(n)?;
    // Digit-reversal permutation for this stage order (same
    // formula as fft_smooth), built with an incremental
    // mixed-radix counter instead of per-index division.
    let radices: Vec<usize> = factors.iter().rev().copied().collect();
    let k = radices.len();
    let mut place = vec![1usize; k];
    for idx in (0..k.saturating_sub(1)).rev() {
        place[idx] = place[idx + 1] * radices[idx + 1];
    }
    let mut rev = vec![0u32; n];
    let mut digits = vec![0usize; k];
    let mut cur = 0usize;
    for slot in rev.iter_mut() {
        *slot = cur as u32;
        for idx in 0..k {
            digits[idx] += 1;
            cur += place[idx];
            if digits[idx] < radices[idx] {
                break;
            }
            digits[idx] = 0;
            cur -= radices[idx] * place[idx];
        }
    }
    // Per-stage twiddle tables. Built by f64 recurrence (one trig
    // call per j) and rounded to f32; total size is O(n).
    let mut stages = Vec::with_capacity(factors.len());
    let mut l = 1usize;
    for &p in &factors {
        let size = l * p;
        let mut tw_re = vec![0f32; (p - 1) * l];
        let mut tw_im = vec![0f32; (p - 1) * l];
        for j in 1..p {
            let step = Complex::exp_i(-2.0 * PI * j as f64 / size as f64);
            let mut cur = Complex::new(1.0, 0.0);
            for k in 0..l {
                tw_re[(j - 1) * l + k] = cur.re as f32;
                tw_im[(j - 1) * l + k] = cur.im as f32;
                cur = cur * step;
            }
        }
        stages.push(Stage32 { p, l, tw_re, tw_im });
        l = size;
    }
    Some(Plan32 { n, rev, stages })
}

/// In-place forward FFT; input must already be digit-reversed
/// according to `plan.rev`. Split re/im buffers keep the inner
/// loops contiguous in k for the autovectoriser.
fn fft32_inplace(re: &mut [f32], im: &mut [f32], plan: &Plan32) {
    debug_assert_eq!(re.len(), plan.n);
    debug_assert_eq!(im.len(), plan.n);
    // Runtime AVX2/FMA dispatch: the stage kernels are
    // #[inline(always)] so inlining them into a target_feature
    // wrapper lets the autovectoriser emit AVX2/FMA for the
    // contiguous-in-k inner loops, with the plain build as the
    // fallback on CPUs without them. Detected once.
    #[cfg(target_arch = "x86_64")]
    let avx = {
        static AVX: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
        *AVX.get_or_init(|| {
            std::is_x86_feature_detected!("avx2") && std::is_x86_feature_detected!("fma")
        })
    };
    #[cfg(not(target_arch = "x86_64"))]
    let avx = false;
    for stage in &plan.stages {
        // SAFETY: stage.l * stage.p divides plan.n by construction
        // (factors multiply to n), tw has (p-1)*l entries, and the
        // kernels only index base + t*l + k with base+size <= n,
        // t < p, k < l, plus tw[(j-1)*l + k] with j < p. The AVX
        // wrappers are only called when AVX2+FMA were detected.
        unsafe {
            if avx {
                #[cfg(target_arch = "x86_64")]
                match stage.p {
                    2 => stage_radix2_avx(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    3 => stage_radix3_avx(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    4 => stage_radix4_avx(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    5 => stage_radix5_avx(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    _ => stage_generic_avx(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                }
                #[cfg(not(target_arch = "x86_64"))]
                unreachable!()
            } else {
                match stage.p {
                    2 => stage_radix2(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    3 => stage_radix3(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    4 => stage_radix4(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    5 => stage_radix5(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                    _ => stage_generic(re.as_mut_ptr(), im.as_mut_ptr(), plan.n, stage),
                }
            }
        }
    }
}

/// Load v_j = x[base + j*l + k] with its twiddle applied (j > 0).
#[inline(always)]
unsafe fn load_tw(
    re: *const f32,
    im: *const f32,
    base: usize,
    j: usize,
    l: usize,
    k: usize,
    tw_re: *const f32,
    tw_im: *const f32,
) -> (f32, f32) {
    let idx = base + j * l + k;
    let (a, b) = (*re.add(idx), *im.add(idx));
    if j == 0 {
        (a, b)
    } else {
        let (wr, wi) = (*tw_re.add((j - 1) * l + k), *tw_im.add((j - 1) * l + k));
        (a * wr - b * wi, a * wi + b * wr)
    }
}

#[inline(always)]
unsafe fn store(
    re: *mut f32,
    im: *mut f32,
    base: usize,
    t: usize,
    l: usize,
    k: usize,
    v: (f32, f32),
) {
    let idx = base + t * l + k;
    *re.add(idx) = v.0;
    *im.add(idx) = v.1;
}

#[inline(always)]
fn butterfly2(v0: (f32, f32), v1: (f32, f32)) -> [(f32, f32); 2] {
    [(v0.0 + v1.0, v0.1 + v1.1), (v0.0 - v1.0, v0.1 - v1.1)]
}

#[inline(always)]
fn butterfly3(v0: (f32, f32), v1: (f32, f32), v2: (f32, f32)) -> [(f32, f32); 3] {
    // W = exp(-2pi i/3) = -1/2 - i*sqrt(3)/2.
    const S: f32 = 0.866_025_4;
    let t1 = (v1.0 + v2.0, v1.1 + v2.1);
    let t2 = (v1.0 - v2.0, v1.1 - v2.1);
    let mid = (v0.0 - 0.5 * t1.0, v0.1 - 0.5 * t1.1);
    [
        (v0.0 + t1.0, v0.1 + t1.1),
        (mid.0 + S * t2.1, mid.1 - S * t2.0),
        (mid.0 - S * t2.1, mid.1 + S * t2.0),
    ]
}

#[inline(always)]
fn butterfly4(v0: (f32, f32), v1: (f32, f32), v2: (f32, f32), v3: (f32, f32)) -> [(f32, f32); 4] {
    let s02 = (v0.0 + v2.0, v0.1 + v2.1);
    let d02 = (v0.0 - v2.0, v0.1 - v2.1);
    let s13 = (v1.0 + v3.0, v1.1 + v3.1);
    let d13 = (v1.0 - v3.0, v1.1 - v3.1);
    [
        (s02.0 + s13.0, s02.1 + s13.1),
        (d02.0 + d13.1, d02.1 - d13.0),
        (s02.0 - s13.0, s02.1 - s13.1),
        (d02.0 - d13.1, d02.1 + d13.0),
    ]
}

#[inline(always)]
fn butterfly5(
    v0: (f32, f32),
    v1: (f32, f32),
    v2: (f32, f32),
    v3: (f32, f32),
    v4: (f32, f32),
) -> [(f32, f32); 5] {
    // cos/sin of 72 and 144 degrees.
    const YA: f32 = 0.309_016_99;
    const YB: f32 = 0.951_056_52;
    const YC: f32 = -0.809_016_99;
    const YD: f32 = 0.587_785_25;
    let t1 = (v1.0 + v4.0, v1.1 + v4.1);
    let t2 = (v2.0 + v3.0, v2.1 + v3.1);
    let t3 = (v1.0 - v4.0, v1.1 - v4.1);
    let t4 = (v2.0 - v3.0, v2.1 - v3.1);
    let a1 = (v0.0 + YA * t1.0 + YC * t2.0, v0.1 + YA * t1.1 + YC * t2.1);
    let b1 = (YB * t3.0 + YD * t4.0, YB * t3.1 + YD * t4.1);
    let a2 = (v0.0 + YC * t1.0 + YA * t2.0, v0.1 + YC * t1.1 + YA * t2.1);
    let b2 = (YB * t4.0 - YD * t3.0, YB * t4.1 - YD * t3.1);
    [
        (v0.0 + t1.0 + t2.0, v0.1 + t1.1 + t2.1),
        (a1.0 + b1.1, a1.1 - b1.0),
        (a2.0 - b2.1, a2.1 + b2.0),
        (a2.0 + b2.1, a2.1 - b2.0),
        (a1.0 - b1.1, a1.1 + b1.0),
    ]
}

macro_rules! scalar_stage {
    ($name:ident, $p:expr, $butterfly:ident) => {
        #[inline(always)]
        unsafe fn $name(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
            let l = stage.l;
            let (tw_re, tw_im) = (stage.tw_re.as_ptr(), stage.tw_im.as_ptr());
            let mut base = 0;
            while base < n {
                for k in 0..l {
                    let mut v = [(0f32, 0f32); $p];
                    for (j, slot) in v.iter_mut().enumerate() {
                        *slot = load_tw(re, im, base, j, l, k, tw_re, tw_im);
                    }
                    // The butterfly arity matches $p by construction
                    // at each macro invocation below.
                    let out = $butterfly(v);
                    for (t, value) in out.into_iter().enumerate() {
                        store(re, im, base, t, l, k, value);
                    }
                }
                base += $p * l;
            }
        }
    };
}

// Arity adapters so the macro can pass the loaded array whole.
#[inline(always)]
fn butterfly2_arr(v: [(f32, f32); 2]) -> [(f32, f32); 2] {
    butterfly2(v[0], v[1])
}
#[inline(always)]
fn butterfly3_arr(v: [(f32, f32); 3]) -> [(f32, f32); 3] {
    butterfly3(v[0], v[1], v[2])
}
#[inline(always)]
fn butterfly4_arr(v: [(f32, f32); 4]) -> [(f32, f32); 4] {
    butterfly4(v[0], v[1], v[2], v[3])
}
#[inline(always)]
fn butterfly5_arr(v: [(f32, f32); 5]) -> [(f32, f32); 5] {
    butterfly5(v[0], v[1], v[2], v[3], v[4])
}

scalar_stage!(stage_radix2, 2, butterfly2_arr);
scalar_stage!(stage_radix3, 3, butterfly3_arr);
scalar_stage!(stage_radix4, 4, butterfly4_arr);
scalar_stage!(stage_radix5, 5, butterfly5_arr);

// Explicit AVX2/FMA kernels: 8 k-lanes at a time over the split
// re/im buffers. The autovectoriser does not fire on the scalar
// form (load/store streams alias through raw pointers), and
// pocketfft -- the NumPy competition -- is SIMD, so this is
// where parity with NumPy latency is won. Scalar tail for
// l % 8, reusing the same butterfly helpers.
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn stage_radix2_avx(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
    use std::arch::x86_64::*;
    let l = stage.l;
    let (tw_re, tw_im) = (stage.tw_re.as_ptr(), stage.tw_im.as_ptr());
    let mut base = 0;
    while base < n {
        let mut k = 0;
        while k + 8 <= l {
            let v0r = _mm256_loadu_ps(re.add(base + k));
            let v0i = _mm256_loadu_ps(im.add(base + k));
            let ar = _mm256_loadu_ps(re.add(base + l + k));
            let ai = _mm256_loadu_ps(im.add(base + l + k));
            let wr = _mm256_loadu_ps(tw_re.add(k));
            let wi = _mm256_loadu_ps(tw_im.add(k));
            let v1r = _mm256_fnmadd_ps(ai, wi, _mm256_mul_ps(ar, wr));
            let v1i = _mm256_fmadd_ps(ar, wi, _mm256_mul_ps(ai, wr));
            _mm256_storeu_ps(re.add(base + k), _mm256_add_ps(v0r, v1r));
            _mm256_storeu_ps(im.add(base + k), _mm256_add_ps(v0i, v1i));
            _mm256_storeu_ps(re.add(base + l + k), _mm256_sub_ps(v0r, v1r));
            _mm256_storeu_ps(im.add(base + l + k), _mm256_sub_ps(v0i, v1i));
            k += 8;
        }
        while k < l {
            let out = butterfly2(
                load_tw(re, im, base, 0, l, k, tw_re, tw_im),
                load_tw(re, im, base, 1, l, k, tw_re, tw_im),
            );
            for (t, value) in out.into_iter().enumerate() {
                store(re, im, base, t, l, k, value);
            }
            k += 1;
        }
        base += 2 * l;
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn stage_radix3_avx(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
    use std::arch::x86_64::*;
    let l = stage.l;
    let (tw_re, tw_im) = (stage.tw_re.as_ptr(), stage.tw_im.as_ptr());
    let s = _mm256_set1_ps(0.866_025_4);
    let half = _mm256_set1_ps(0.5);
    let mut base = 0;
    while base < n {
        let mut k = 0;
        while k + 8 <= l {
            let mut vr = [_mm256_setzero_ps(); 3];
            let mut vi = [_mm256_setzero_ps(); 3];
            for j in 0..3 {
                let ar = _mm256_loadu_ps(re.add(base + j * l + k));
                let ai = _mm256_loadu_ps(im.add(base + j * l + k));
                if j == 0 {
                    vr[j] = ar;
                    vi[j] = ai;
                } else {
                    let wr = _mm256_loadu_ps(tw_re.add((j - 1) * l + k));
                    let wi = _mm256_loadu_ps(tw_im.add((j - 1) * l + k));
                    vr[j] = _mm256_fnmadd_ps(ai, wi, _mm256_mul_ps(ar, wr));
                    vi[j] = _mm256_fmadd_ps(ar, wi, _mm256_mul_ps(ai, wr));
                }
            }
            let t1r = _mm256_add_ps(vr[1], vr[2]);
            let t1i = _mm256_add_ps(vi[1], vi[2]);
            let t2r = _mm256_sub_ps(vr[1], vr[2]);
            let t2i = _mm256_sub_ps(vi[1], vi[2]);
            let midr = _mm256_fnmadd_ps(half, t1r, vr[0]);
            let midi = _mm256_fnmadd_ps(half, t1i, vi[0]);
            _mm256_storeu_ps(re.add(base + k), _mm256_add_ps(vr[0], t1r));
            _mm256_storeu_ps(im.add(base + k), _mm256_add_ps(vi[0], t1i));
            _mm256_storeu_ps(re.add(base + l + k), _mm256_fmadd_ps(s, t2i, midr));
            _mm256_storeu_ps(im.add(base + l + k), _mm256_fnmadd_ps(s, t2r, midi));
            _mm256_storeu_ps(re.add(base + 2 * l + k), _mm256_fnmadd_ps(s, t2i, midr));
            _mm256_storeu_ps(im.add(base + 2 * l + k), _mm256_fmadd_ps(s, t2r, midi));
            k += 8;
        }
        while k < l {
            let out = butterfly3(
                load_tw(re, im, base, 0, l, k, tw_re, tw_im),
                load_tw(re, im, base, 1, l, k, tw_re, tw_im),
                load_tw(re, im, base, 2, l, k, tw_re, tw_im),
            );
            for (t, value) in out.into_iter().enumerate() {
                store(re, im, base, t, l, k, value);
            }
            k += 1;
        }
        base += 3 * l;
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn stage_radix4_avx(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
    use std::arch::x86_64::*;
    let l = stage.l;
    let (tw_re, tw_im) = (stage.tw_re.as_ptr(), stage.tw_im.as_ptr());
    let mut base = 0;
    while base < n {
        let mut k = 0;
        while k + 8 <= l {
            let mut vr = [_mm256_setzero_ps(); 4];
            let mut vi = [_mm256_setzero_ps(); 4];
            for j in 0..4 {
                let ar = _mm256_loadu_ps(re.add(base + j * l + k));
                let ai = _mm256_loadu_ps(im.add(base + j * l + k));
                if j == 0 {
                    vr[j] = ar;
                    vi[j] = ai;
                } else {
                    let wr = _mm256_loadu_ps(tw_re.add((j - 1) * l + k));
                    let wi = _mm256_loadu_ps(tw_im.add((j - 1) * l + k));
                    vr[j] = _mm256_fnmadd_ps(ai, wi, _mm256_mul_ps(ar, wr));
                    vi[j] = _mm256_fmadd_ps(ar, wi, _mm256_mul_ps(ai, wr));
                }
            }
            let s02r = _mm256_add_ps(vr[0], vr[2]);
            let s02i = _mm256_add_ps(vi[0], vi[2]);
            let d02r = _mm256_sub_ps(vr[0], vr[2]);
            let d02i = _mm256_sub_ps(vi[0], vi[2]);
            let s13r = _mm256_add_ps(vr[1], vr[3]);
            let s13i = _mm256_add_ps(vi[1], vi[3]);
            let d13r = _mm256_sub_ps(vr[1], vr[3]);
            let d13i = _mm256_sub_ps(vi[1], vi[3]);
            _mm256_storeu_ps(re.add(base + k), _mm256_add_ps(s02r, s13r));
            _mm256_storeu_ps(im.add(base + k), _mm256_add_ps(s02i, s13i));
            _mm256_storeu_ps(re.add(base + l + k), _mm256_add_ps(d02r, d13i));
            _mm256_storeu_ps(im.add(base + l + k), _mm256_sub_ps(d02i, d13r));
            _mm256_storeu_ps(re.add(base + 2 * l + k), _mm256_sub_ps(s02r, s13r));
            _mm256_storeu_ps(im.add(base + 2 * l + k), _mm256_sub_ps(s02i, s13i));
            _mm256_storeu_ps(re.add(base + 3 * l + k), _mm256_sub_ps(d02r, d13i));
            _mm256_storeu_ps(im.add(base + 3 * l + k), _mm256_add_ps(d02i, d13r));
            k += 8;
        }
        while k < l {
            let out = butterfly4(
                load_tw(re, im, base, 0, l, k, tw_re, tw_im),
                load_tw(re, im, base, 1, l, k, tw_re, tw_im),
                load_tw(re, im, base, 2, l, k, tw_re, tw_im),
                load_tw(re, im, base, 3, l, k, tw_re, tw_im),
            );
            for (t, value) in out.into_iter().enumerate() {
                store(re, im, base, t, l, k, value);
            }
            k += 1;
        }
        base += 4 * l;
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn stage_radix5_avx(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
    use std::arch::x86_64::*;
    let l = stage.l;
    let (tw_re, tw_im) = (stage.tw_re.as_ptr(), stage.tw_im.as_ptr());
    let ya = _mm256_set1_ps(0.309_016_99);
    let yb = _mm256_set1_ps(0.951_056_52);
    let yc = _mm256_set1_ps(-0.809_016_99);
    let yd = _mm256_set1_ps(0.587_785_25);
    let mut base = 0;
    while base < n {
        let mut k = 0;
        while k + 8 <= l {
            let mut vr = [_mm256_setzero_ps(); 5];
            let mut vi = [_mm256_setzero_ps(); 5];
            for j in 0..5 {
                let ar = _mm256_loadu_ps(re.add(base + j * l + k));
                let ai = _mm256_loadu_ps(im.add(base + j * l + k));
                if j == 0 {
                    vr[j] = ar;
                    vi[j] = ai;
                } else {
                    let wr = _mm256_loadu_ps(tw_re.add((j - 1) * l + k));
                    let wi = _mm256_loadu_ps(tw_im.add((j - 1) * l + k));
                    vr[j] = _mm256_fnmadd_ps(ai, wi, _mm256_mul_ps(ar, wr));
                    vi[j] = _mm256_fmadd_ps(ar, wi, _mm256_mul_ps(ai, wr));
                }
            }
            let t1r = _mm256_add_ps(vr[1], vr[4]);
            let t1i = _mm256_add_ps(vi[1], vi[4]);
            let t2r = _mm256_add_ps(vr[2], vr[3]);
            let t2i = _mm256_add_ps(vi[2], vi[3]);
            let t3r = _mm256_sub_ps(vr[1], vr[4]);
            let t3i = _mm256_sub_ps(vi[1], vi[4]);
            let t4r = _mm256_sub_ps(vr[2], vr[3]);
            let t4i = _mm256_sub_ps(vi[2], vi[3]);
            let a1r = _mm256_fmadd_ps(yc, t2r, _mm256_fmadd_ps(ya, t1r, vr[0]));
            let a1i = _mm256_fmadd_ps(yc, t2i, _mm256_fmadd_ps(ya, t1i, vi[0]));
            let b1r = _mm256_fmadd_ps(yd, t4r, _mm256_mul_ps(yb, t3r));
            let b1i = _mm256_fmadd_ps(yd, t4i, _mm256_mul_ps(yb, t3i));
            let a2r = _mm256_fmadd_ps(ya, t2r, _mm256_fmadd_ps(yc, t1r, vr[0]));
            let a2i = _mm256_fmadd_ps(ya, t2i, _mm256_fmadd_ps(yc, t1i, vi[0]));
            let b2r = _mm256_fnmadd_ps(yd, t3r, _mm256_mul_ps(yb, t4r));
            let b2i = _mm256_fnmadd_ps(yd, t3i, _mm256_mul_ps(yb, t4i));
            _mm256_storeu_ps(
                re.add(base + k),
                _mm256_add_ps(vr[0], _mm256_add_ps(t1r, t2r)),
            );
            _mm256_storeu_ps(
                im.add(base + k),
                _mm256_add_ps(vi[0], _mm256_add_ps(t1i, t2i)),
            );
            _mm256_storeu_ps(re.add(base + l + k), _mm256_add_ps(a1r, b1i));
            _mm256_storeu_ps(im.add(base + l + k), _mm256_sub_ps(a1i, b1r));
            _mm256_storeu_ps(re.add(base + 2 * l + k), _mm256_sub_ps(a2r, b2i));
            _mm256_storeu_ps(im.add(base + 2 * l + k), _mm256_add_ps(a2i, b2r));
            _mm256_storeu_ps(re.add(base + 3 * l + k), _mm256_add_ps(a2r, b2i));
            _mm256_storeu_ps(im.add(base + 3 * l + k), _mm256_sub_ps(a2i, b2r));
            _mm256_storeu_ps(re.add(base + 4 * l + k), _mm256_sub_ps(a1r, b1i));
            _mm256_storeu_ps(im.add(base + 4 * l + k), _mm256_add_ps(a1i, b1r));
            k += 8;
        }
        while k < l {
            let out = butterfly5(
                load_tw(re, im, base, 0, l, k, tw_re, tw_im),
                load_tw(re, im, base, 1, l, k, tw_re, tw_im),
                load_tw(re, im, base, 2, l, k, tw_re, tw_im),
                load_tw(re, im, base, 3, l, k, tw_re, tw_im),
                load_tw(re, im, base, 4, l, k, tw_re, tw_im),
            );
            for (t, value) in out.into_iter().enumerate() {
                store(re, im, base, t, l, k, value);
            }
            k += 1;
        }
        base += 5 * l;
    }
}

/// Radix 7/11/13 via conjugate symmetry: pair j with p-j so each
/// output pair costs (p-1)/2 real-coefficient terms instead of a
/// full p-by-p complex matrix multiply.
#[inline(always)]
unsafe fn stage_generic(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
    let p = stage.p;
    let l = stage.l;
    let h = (p - 1) / 2;
    let (tw_re, tw_im) = (stage.tw_re.as_ptr(), stage.tw_im.as_ptr());
    // cos/sin(2*pi*j*t/p) for j, t in 1..=h.
    let mut cos = [[0f32; 6]; 6];
    let mut sin = [[0f32; 6]; 6];
    for t in 1..=h {
        for j in 1..=h {
            let angle = 2.0 * PI * (j * t) as f64 / p as f64;
            cos[t - 1][j - 1] = angle.cos() as f32;
            sin[t - 1][j - 1] = angle.sin() as f32;
        }
    }
    let mut base = 0;
    while base < n {
        for k in 0..l {
            let mut v = [(0f32, 0f32); 13];
            for j in 0..p {
                v[j] = load_tw(re, im, base, j, l, k, tw_re, tw_im);
            }
            let mut tsum = [(0f32, 0f32); 6];
            let mut tdif = [(0f32, 0f32); 6];
            let mut out0 = v[0];
            for j in 1..=h {
                tsum[j - 1] = (v[j].0 + v[p - j].0, v[j].1 + v[p - j].1);
                tdif[j - 1] = (v[j].0 - v[p - j].0, v[j].1 - v[p - j].1);
                out0.0 += tsum[j - 1].0;
                out0.1 += tsum[j - 1].1;
            }
            store(re, im, base, 0, l, k, out0);
            for t in 1..=h {
                let (mut ar, mut ai) = v[0];
                let (mut br, mut bi) = (0f32, 0f32);
                for j in 1..=h {
                    let c = cos[t - 1][j - 1];
                    let s = sin[t - 1][j - 1];
                    // c*tsum - i*s*tdif, accumulated split so the
                    // mirror output reuses the same products.
                    ar += c * tsum[j - 1].0;
                    ai += c * tsum[j - 1].1;
                    br += s * tdif[j - 1].1;
                    bi += s * tdif[j - 1].0;
                }
                store(re, im, base, t, l, k, (ar + br, ai - bi));
                store(re, im, base, p - t, l, k, (ar - br, ai + bi));
            }
        }
        base += p * l;
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn stage_generic_avx(re: *mut f32, im: *mut f32, n: usize, stage: &Stage32) {
    stage_generic(re, im, n, stage)
}

/// Buffer pool for conditioning scratch. Profiling showed page
/// faults on fresh mmap-backed Vec allocations dominating the
/// FFT itself at voice lengths, so scratch buffers are recycled
/// through a small global pool (conditioning is already
/// serialised by CONDITION_LOCK; the pool lock is only held for
/// take/recycle). Retained memory is capped.
static BUFFER_POOL: Mutex<Vec<Vec<f32>>> = Mutex::new(Vec::new());
const BUFFER_POOL_MAX_FLOATS: usize = 12_000_000; // ~48 MiB worst case

fn take_f32(n: usize) -> Vec<f32> {
    let mut pool = BUFFER_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    // Best fit: smallest retained buffer that holds n.
    let mut best: Option<usize> = None;
    for (i, buf) in pool.iter().enumerate() {
        if buf.capacity() >= n && best.map_or(true, |b| buf.capacity() < pool[b].capacity()) {
            best = Some(i);
        }
    }
    let mut buf = match best {
        Some(i) => pool.swap_remove(i),
        None => Vec::with_capacity(n),
    };
    drop(pool);
    buf.clear();
    buf.resize(n, 0.0);
    buf
}

fn recycle_f32(buf: Vec<f32>) {
    if buf.capacity() == 0 {
        return;
    }
    let mut pool = BUFFER_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let retained: usize = pool.iter().map(|b| b.capacity()).sum();
    if pool.len() < 24 && retained + buf.capacity() <= BUFFER_POOL_MAX_FLOATS {
        pool.push(buf);
    }
}

static BYTE_POOL: Mutex<Vec<Vec<u8>>> = Mutex::new(Vec::new());

fn take_bytes(n: usize) -> Vec<u8> {
    let mut pool = BYTE_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let mut best: Option<usize> = None;
    for (i, buf) in pool.iter().enumerate() {
        if buf.capacity() >= n && best.map_or(true, |b| buf.capacity() < pool[b].capacity()) {
            best = Some(i);
        }
    }
    let mut buf = match best {
        Some(i) => pool.swap_remove(i),
        None => Vec::with_capacity(n),
    };
    drop(pool);
    buf.clear();
    buf.resize(n, 0);
    buf
}

fn recycle_bytes(buf: Vec<u8>) {
    if buf.capacity() == 0 {
        return;
    }
    let mut pool = BYTE_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let retained: usize = pool.iter().map(|b| b.capacity()).sum();
    if pool.len() < 8 && retained + buf.capacity() <= 16_000_000 {
        pool.push(buf);
    }
}

/// FFT plan cache (digit reversal + twiddle tables), capped so
/// varying utterance lengths cannot grow it without bound.
/// pocketfft caches plans the same way; building twiddles per
/// call also re-faults their pages.
static PLAN_CACHE: Mutex<Vec<(usize, std::sync::Arc<Plan32>)>> = Mutex::new(Vec::new());

fn cached_plan32(n: usize) -> Option<std::sync::Arc<Plan32>> {
    factors32(n)?;
    let mut cache = PLAN_CACHE
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if let Some((_, plan)) = cache.iter().find(|(len, _)| *len == n) {
        return Some(plan.clone());
    }
    let plan = std::sync::Arc::new(plan32(n).expect("smooth length checked above"));
    if cache.len() >= 32 {
        let (_, evicted) = cache.remove(0);
        recycle_plan(evicted);
    }
    cache.push((n, plan.clone()));
    Some(plan)
}

/// Return an evicted plan's twiddle buffers to the pool (the
/// digit-reversal table is u32 and simply drops).
fn recycle_plan(plan: std::sync::Arc<Plan32>) {
    if let Ok(plan) = std::sync::Arc::try_unwrap(plan) {
        for stage in plan.stages {
            recycle_f32(stage.tw_re);
            recycle_f32(stage.tw_im);
        }
    }
}

fn recycle_bluestein(entry: std::sync::Arc<Bluestein32>) {
    if let Ok(entry) = std::sync::Arc::try_unwrap(entry) {
        recycle_f32(entry.chirp_re);
        recycle_f32(entry.chirp_im);
        recycle_f32(entry.kernel_re);
        recycle_f32(entry.kernel_im);
    }
}

/// Smallest 13-smooth length >= `need`, for Bluestein
/// convolution: often well under the next power of two
/// (48001 -> 48600 rather than 65536).
fn smooth_size_at_least(need: usize) -> usize {
    let mut best = need.next_power_of_two();
    let mut v13 = 1usize;
    while v13 < best {
        let mut v11 = v13;
        while v11 < best {
            let mut v7 = v11;
            while v7 < best {
                let mut v5 = v7;
                while v5 < best {
                    let mut v3 = v5;
                    while v3 < best {
                        // Fill the remainder with a power of two.
                        let rem = need.div_ceil(v3);
                        let cand = v3 * rem.next_power_of_two();
                        if cand >= need && cand < best {
                            best = cand;
                        }
                        match v3.checked_mul(3) {
                            Some(next) => v3 = next,
                            None => break,
                        }
                    }
                    match v5.checked_mul(5) {
                        Some(next) => v5 = next,
                        None => break,
                    }
                }
                match v7.checked_mul(7) {
                    Some(next) => v7 = next,
                    None => break,
                }
            }
            match v11.checked_mul(11) {
                Some(next) => v11 = next,
                None => break,
            }
        }
        match v13.checked_mul(13) {
            Some(next) => v13 = next,
            None => break,
        }
    }
    best
}

struct Bluestein32 {
    size: usize,
    plan: std::sync::Arc<Plan32>,
    chirp_re: Vec<f32>,
    chirp_im: Vec<f32>,
    kernel_re: Vec<f32>,
    kernel_im: Vec<f32>,
}

static BLUESTEIN_CACHE: Mutex<Vec<(usize, std::sync::Arc<Bluestein32>)>> = Mutex::new(Vec::new());

fn bluestein32(n: usize) -> std::sync::Arc<Bluestein32> {
    let size = smooth_size_at_least(2 * n - 1);
    // Only cache modest sizes; a 60 s prime-ish length would pin
    // tens of MiB of kernel spectrum for a rare shape.
    let cacheable = size <= 1 << 18;
    if cacheable {
        let cache = BLUESTEIN_CACHE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some((_, entry)) = cache.iter().find(|(len, _)| *len == n) {
            return entry.clone();
        }
        drop(cache);
    }
    let plan = cached_plan32(size).expect("smooth size by construction");
    // Chirps by blocked f64 recurrence (direct trig restart
    // every 1024 so phase error cannot accumulate).
    let mut chirp_re = take_f32(n);
    let mut chirp_im = take_f32(n);
    let step2 = Complex::exp_i(-2.0 * PI / n as f64);
    let mut i = 0;
    while i < n {
        let mut cur = chirp(i, n);
        let mut ratio = Complex::exp_i(-PI * (2 * i + 1) as f64 / n as f64);
        let end = (i + 1024).min(n);
        while i < end {
            chirp_re[i] = cur.re as f32;
            chirp_im[i] = cur.im as f32;
            cur = cur * ratio;
            ratio = ratio * step2;
            i += 1;
        }
    }
    let mut kernel_re = take_f32(size);
    let mut kernel_im = take_f32(size);
    kernel_re[plan.rev[0] as usize] = 1.0;
    for i in 1..n {
        let r = plan.rev[i] as usize;
        kernel_re[r] = chirp_re[i];
        kernel_im[r] = -chirp_im[i];
        let r = plan.rev[size - i] as usize;
        kernel_re[r] = chirp_re[i];
        kernel_im[r] = -chirp_im[i];
    }
    fft32_inplace(&mut kernel_re, &mut kernel_im, &plan);
    let entry = std::sync::Arc::new(Bluestein32 {
        size,
        plan,
        chirp_re,
        chirp_im,
        kernel_re,
        kernel_im,
    });
    if cacheable {
        let mut cache = BLUESTEIN_CACHE
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if cache.len() >= 8 {
            let (_, evicted) = cache.remove(0);
            recycle_bluestein(evicted);
        }
        cache.push((n, entry.clone()));
    }
    entry
}

/// Scatter natural-order input into digit-reversed order.
/// Returned buffers come from the pool; recycle them.
fn scatter_rev(src_re: &[f32], src_im: &[f32], plan: &Plan32) -> (Vec<f32>, Vec<f32>) {
    let mut re = take_f32(plan.n);
    let mut im = take_f32(plan.n);
    for i in 0..plan.n {
        let r = plan.rev[i] as usize;
        re[r] = src_re[i];
        im[r] = src_im[i];
    }
    (re, im)
}

/// Forward f32 FFT of arbitrary length (smooth mixed-radix, else
/// Bluestein over a radix-4 power-of-two FFT). Natural order in
/// and out. Returned buffers come from the pool; recycle them.
fn fft32_any(src_re: &[f32], src_im: &[f32]) -> (Vec<f32>, Vec<f32>) {
    let n = src_re.len();
    if n == 0 {
        return (Vec::new(), Vec::new());
    }
    if n == 1 {
        let mut re = take_f32(1);
        let mut im = take_f32(1);
        re[0] = src_re[0];
        im[0] = src_im[0];
        return (re, im);
    }
    if let Some(plan) = cached_plan32(n) {
        let (mut re, mut im) = scatter_rev(src_re, src_im, &plan);
        fft32_inplace(&mut re, &mut im, &plan);
        return (re, im);
    }
    let blue = bluestein32(n);
    let size = blue.size;
    let mut a_re = take_f32(size);
    let mut a_im = take_f32(size);
    for i in 0..n {
        let (cr, ci) = (blue.chirp_re[i], blue.chirp_im[i]);
        let r = blue.plan.rev[i] as usize;
        a_re[r] = src_re[i] * cr - src_im[i] * ci;
        a_im[r] = src_re[i] * ci + src_im[i] * cr;
    }
    fft32_inplace(&mut a_re, &mut a_im, &blue.plan);
    for i in 0..size {
        let (ar, ai) = (a_re[i], a_im[i]);
        a_re[i] = ar * blue.kernel_re[i] - ai * blue.kernel_im[i];
        a_im[i] = ar * blue.kernel_im[i] + ai * blue.kernel_re[i];
    }
    // Inverse via conjugate trick, scattering the conjugate
    // spectrum straight into digit-reversed order.
    let mut inv_re = take_f32(size);
    let mut inv_im = take_f32(size);
    for i in 0..size {
        let r = blue.plan.rev[i] as usize;
        inv_re[r] = a_re[i];
        inv_im[r] = -a_im[i];
    }
    recycle_f32(a_re);
    recycle_f32(a_im);
    let (mut a_re, mut a_im) = (inv_re, inv_im);
    fft32_inplace(&mut a_re, &mut a_im, &blue.plan);
    let scale = 1.0 / size as f32;
    let mut out_re = take_f32(n);
    let mut out_im = take_f32(n);
    for i in 0..n {
        let (cr, ci) = (blue.chirp_re[i], blue.chirp_im[i]);
        let (ar, ai) = (a_re[i] * scale, -a_im[i] * scale);
        out_re[i] = ar * cr - ai * ci;
        out_im[i] = ar * ci + ai * cr;
    }
    recycle_f32(a_re);
    recycle_f32(a_im);
    (out_re, out_im)
}

/// Inverse f32 FFT (conjugate trick over fft32_any), scaled 1/n.
/// Returned buffers come from the pool; recycle them.
fn ifft32_any(src_re: &[f32], src_im: &[f32]) -> (Vec<f32>, Vec<f32>) {
    let n = src_re.len();
    let mut conj_im = take_f32(n);
    for i in 0..n {
        conj_im[i] = -src_im[i];
    }
    let (mut re, mut im) = fft32_any(src_re, &conj_im);
    recycle_f32(conj_im);
    let scale = 1.0 / n as f32;
    for i in 0..n {
        re[i] *= scale;
        im[i] = -im[i] * scale;
    }
    (re, im)
}

fn highpass_gain(bin: usize, total: usize) -> f32 {
    let freq = bin as f64 * SAMPLE_RATE / total as f64;
    ((freq - 50.0) / 40.0).clamp(0.0, 1.0) as f32
}

/// Rewrite the packed spectrum bins whose highpass gain is not 1
/// (see condition_fast_even). `spec_*` is the half-size packed
/// spectrum for padded length `total`.
fn rewrite_low_bins(spec_re: &mut [f32], spec_im: &mut [f32], total: usize) {
    let m = total / 2;
    // Bin k of the full rFFT has gain < 1 iff k * 16000 / total
    // < 90. Each such k (1 <= k < m/2 here, since total >= 8000)
    // pairs with mirror bin m-k, whose gain is 1; both packed
    // bins Z[k], Z[m-k] are rebuilt from the filtered pair. All
    // other packed bins are already exactly what the inverse
    // transform needs.
    let k_limit = ((90.0 * total as f64 / SAMPLE_RATE).ceil() as usize).min(m / 2);
    // k = 0 / Nyquist pair: X[0] = Z0.re + Z0.im,
    // X[m] = Z0.re - Z0.im (both real).
    {
        let (zr, zi) = (spec_re[0], spec_im[0]);
        let x0 = (zr + zi) * highpass_gain(0, total);
        let xm = (zr - zi) * highpass_gain(m, total);
        spec_re[0] = 0.5 * (x0 + xm);
        spec_im[0] = 0.5 * (x0 - xm);
    }
    // W^k = exp(-pi*i*k/m) by f64 recurrence.
    let w_step = Complex::exp_i(-PI / m as f64);
    let mut w = Complex::new(1.0, 0.0);
    for k in 1..k_limit {
        w = w * w_step;
        let (wr, wi) = (w.re as f32, w.im as f32);
        let zk = (spec_re[k], spec_im[k]);
        let zmk = (spec_re[m - k], spec_im[m - k]);
        // E = (Z[k] + conj(Z[m-k]))/2, O = (Z[k] - conj(Z[m-k]))/(2i)
        let e = (0.5 * (zk.0 + zmk.0), 0.5 * (zk.1 - zmk.1));
        let o = (0.5 * (zk.1 + zmk.1), -0.5 * (zk.0 - zmk.0));
        // X[k] = E + W^k*O; conj(X[m-k]) = E - W^k*O.
        let wo = (wr * o.0 - wi * o.1, wr * o.1 + wi * o.0);
        let gk = highpass_gain(k, total);
        let gmk = highpass_gain(m - k, total);
        let xk = ((e.0 + wo.0) * gk, (e.1 + wo.1) * gk);
        let xmk_conj = ((e.0 - wo.0) * gmk, (e.1 - wo.1) * gmk);
        // Repack: E' = (X[k] + conj(X[m-k]))/2,
        // W^k*O' = (X[k] - conj(X[m-k]))/2, Z'[k] = E' + i*O',
        // Z'[m-k] = conj(E' - i*O').
        let e2 = (0.5 * (xk.0 + xmk_conj.0), 0.5 * (xk.1 + xmk_conj.1));
        let wo2 = (0.5 * (xk.0 - xmk_conj.0), 0.5 * (xk.1 - xmk_conj.1));
        let o2 = (wr * wo2.0 + wi * wo2.1, wr * wo2.1 - wi * wo2.0);
        spec_re[k] = e2.0 - o2.1;
        spec_im[k] = e2.1 + o2.0;
        spec_re[m - k] = e2.0 + o2.1;
        spec_im[m - k] = -(e2.1 - o2.0);
    }
}

/// Fast conditioning for even padded length via real-input
/// packing. `centered` is the DC-removed input (length n, padded
/// length total = n + 2*PAD, even). Output buffer is pooled;
/// the caller recycles it after use.
fn condition_fast_even(centered: &[f32], total: usize) -> Vec<f32> {
    let m = total / 2;
    let mut output = take_f32(total);
    if let Some(plan) = cached_plan32(m) {
        // Smooth half-length: pack straight into digit-reversed
        // order, transform in place, then inverse-scatter the
        // conjugate spectrum into a second buffer. No copies.
        let mut re = take_f32(m);
        let mut im = take_f32(m);
        for (i, &sample) in centered.iter().enumerate() {
            let pos = PAD_SAMPLES + i;
            let r = plan.rev[pos / 2] as usize;
            if pos % 2 == 0 {
                re[r] = sample;
            } else {
                im[r] = sample;
            }
        }
        fft32_inplace(&mut re, &mut im, &plan);
        rewrite_low_bins(&mut re, &mut im, total);
        let mut inv_re = take_f32(m);
        let mut inv_im = take_f32(m);
        for i in 0..m {
            let r = plan.rev[i] as usize;
            inv_re[r] = re[i];
            inv_im[r] = -im[i];
        }
        recycle_f32(re);
        recycle_f32(im);
        fft32_inplace(&mut inv_re, &mut inv_im, &plan);
        let scale = 1.0 / m as f32;
        for k in 0..m {
            output[2 * k] = inv_re[k] * scale;
            output[2 * k + 1] = -inv_im[k] * scale;
        }
        recycle_f32(inv_re);
        recycle_f32(inv_im);
        return output;
    }
    // Non-smooth half-length: generic packed FFT (Bluestein).
    let mut z_re = take_f32(m);
    let mut z_im = take_f32(m);
    for (i, &sample) in centered.iter().enumerate() {
        let pos = PAD_SAMPLES + i;
        if pos % 2 == 0 {
            z_re[pos / 2] = sample;
        } else {
            z_im[pos / 2] = sample;
        }
    }
    let (mut spec_re, mut spec_im) = fft32_any(&z_re, &z_im);
    recycle_f32(z_re);
    recycle_f32(z_im);
    rewrite_low_bins(&mut spec_re, &mut spec_im, total);
    let (out_re, out_im) = ifft32_any(&spec_re, &spec_im);
    recycle_f32(spec_re);
    recycle_f32(spec_im);
    for k in 0..m {
        output[2 * k] = out_re[k];
        output[2 * k + 1] = out_im[k];
    }
    recycle_f32(out_re);
    recycle_f32(out_im);
    output
}

/// Fast conditioning for odd padded length: full complex f32 FFT
/// (smooth or Bluestein), gain on every bin, inverse. Output
/// buffer is pooled; the caller recycles it after use.
fn condition_fast_odd(centered: &[f32], total: usize) -> Vec<f32> {
    if let Some(plan) = cached_plan32(total) {
        let mut re = take_f32(total);
        let mut im = take_f32(total);
        for (i, &sample) in centered.iter().enumerate() {
            re[plan.rev[PAD_SAMPLES + i] as usize] = sample;
        }
        fft32_inplace(&mut re, &mut im, &plan);
        for k in 0..total {
            let gain = highpass_gain(k.min(total - k), total);
            if gain != 1.0 {
                re[k] *= gain;
                im[k] *= gain;
            }
        }
        let mut inv_re = take_f32(total);
        let mut inv_im = take_f32(total);
        for i in 0..total {
            let r = plan.rev[i] as usize;
            inv_re[r] = re[i];
            inv_im[r] = -im[i];
        }
        recycle_f32(re);
        recycle_f32(im);
        fft32_inplace(&mut inv_re, &mut inv_im, &plan);
        let scale = 1.0 / total as f32;
        for v in inv_re.iter_mut() {
            *v *= scale;
        }
        recycle_f32(inv_im);
        return inv_re;
    }
    let mut x_re = take_f32(total);
    let x_im = take_f32(total);
    x_re[PAD_SAMPLES..PAD_SAMPLES + centered.len()].copy_from_slice(centered);
    let (mut spec_re, mut spec_im) = fft32_any(&x_re, &x_im);
    recycle_f32(x_re);
    recycle_f32(x_im);
    for k in 0..total {
        let gain = highpass_gain(k.min(total - k), total);
        if gain != 1.0 {
            spec_re[k] *= gain;
            spec_im[k] *= gain;
        }
    }
    let (out_re, out_im) = ifft32_any(&spec_re, &spec_im);
    recycle_f32(spec_re);
    recycle_f32(spec_im);
    recycle_f32(out_im);
    out_re
}

fn apply_peak_gain(output: &mut [f32]) {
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

/// The `voice.py::_condition_audio_python` algorithm, in Rust
/// (f64 reference path; also used for extreme amplitudes).
/// Input is finite 16 kHz mono; output is input length + 8000.
fn condition_f64(samples: &[f32]) -> Vec<f32> {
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

/// Conditioning entry point: fast f32 FFT path, with the f64
/// reference for extreme amplitudes where f32 spectrum values
/// could overflow (far beyond any clipped audio).
fn condition(samples: &[f32]) -> Vec<f32> {
    if samples.is_empty() {
        return Vec::new();
    }
    let mean = pairwise_sum(samples) / samples.len() as f64;
    let mut centered = take_f32(samples.len());
    let mut peak = 0f32;
    for (slot, &sample) in centered.iter_mut().zip(samples) {
        let value = (sample as f64 - mean) as f32;
        peak = peak.max(value.abs());
        *slot = value;
    }
    if peak > 64.0 {
        recycle_f32(centered);
        return condition_f64(samples);
    }
    let total = samples.len() + 2 * PAD_SAMPLES;
    let mut output = if total % 2 == 0 {
        condition_fast_even(&centered, total)
    } else {
        condition_fast_odd(&centered, total)
    };
    recycle_f32(centered);
    apply_peak_gain(&mut output);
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
            let mut buf = take_bytes(n * 4);
            if reader.read_exact(&mut buf).is_err() {
                recycle_bytes(buf);
                return;
            }
            let mut samples = take_f32(n);
            for (slot, c) in samples.iter_mut().zip(buf.chunks_exact(4)) {
                *slot = f32::from_le_bytes([c[0], c[1], c[2], c[3]]);
            }
            if samples.iter().any(|x| !x.is_finite()) {
                recycle_f32(samples);
                recycle_bytes(buf);
                let _ = stream.write_all(b"ERR non_finite\n");
                return;
            }
            let output = {
                let _guard = CONDITION_LOCK
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                condition(&samples)
            };
            recycle_f32(samples);
            // Reuse the input buffer for the reply.
            buf.clear();
            buf.extend_from_slice(format!("CONDITION {}\n", output.len()).as_bytes());
            for sample in &output {
                buf.extend_from_slice(&sample.to_le_bytes());
            }
            recycle_f32(output);
            let _ = stream.write_all(&buf);
            recycle_bytes(buf);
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
    use super::{condition, condition_f64, fft32_any, fft_any, summarize, Complex, PAD_SAMPLES};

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
    #[test]
    fn fft32_any_matches_naive_dft() {
        // Smooth (incl. radix 3/4/5/7/11/13 stages), power-of-two
        // and Bluestein lengths.
        for n in [
            1usize, 2, 3, 4, 5, 7, 11, 12, 13, 25, 26, 30, 49, 60, 64, 100, 121, 125, 17, 22, 240,
            256, 999, 1024, 12000,
        ] {
            let re = lcg_samples(n, 0xbeef + n as u64, -1.0, 1.0);
            let im = lcg_samples(n, 0xf00d + n as u64, -1.0, 1.0);
            let (got_re, got_im) = fft32_any(&re, &im);
            // Naive DFT only where it is cheap; large n checks the
            // round-trip and Parseval instead.
            if n <= 256 {
                for k in 0..n {
                    let mut expected = Complex::default();
                    for j in 0..n {
                        let angle = -2.0 * std::f64::consts::PI * (j * k) as f64 / n as f64;
                        expected = expected
                            + Complex::new(re[j] as f64, im[j] as f64) * Complex::exp_i(angle);
                    }
                    assert!(
                        (got_re[k] as f64 - expected.re).abs() < 1e-3
                            && (got_im[k] as f64 - expected.im).abs() < 1e-3,
                        "n={n} k={k}: got ({}, {}), expected {expected:?}",
                        got_re[k],
                        got_im[k]
                    );
                }
            }
            let (back_re, back_im) = super::ifft32_any(&got_re, &got_im);
            for i in 0..n {
                assert!((back_re[i] - re[i]).abs() < 1e-4, "n={n} i={i}");
                assert!((back_im[i] - im[i]).abs() < 1e-4, "n={n} i={i}");
            }
        }
    }

    #[test]
    fn condition_fast_matches_f64_reference_within_2e6() {
        // The Python parity fuzz asserts atol 2e-6 against NumPy;
        // the fast f32 path must stay inside that against the f64
        // reference too, across even/odd padded lengths (packing
        // vs full FFT), smooth and Bluestein lengths, and the
        // quiet/clipping gain regimes.
        for n in [
            1usize, 17, 999, 4000, 8000, 16000, 16001, 32000, 47999, 48000, 80000,
        ] {
            for (seed, lo, hi) in [
                (11u64, -1.0f32, -0.05f32),
                (22, -1.0, 1.0),
                (33, -0.01, 0.01),
                (44, -2.0, 2.0),
                (55, -0.2, 0.2),
            ] {
                let samples = lcg_samples(n, seed + n as u64, lo, hi);
                let fast = condition(&samples);
                let reference = condition_f64(&samples);
                assert_eq!(fast.len(), reference.len());
                let worst = fast
                    .iter()
                    .zip(&reference)
                    .map(|(a, b)| (a - b).abs())
                    .fold(0f32, f32::max);
                assert!(worst <= 2e-6, "n={n} seed={seed} worst={worst:e}");
            }
            // Sine + DC offset (quiet normalisation regime).
            let sine: Vec<f32> = (0..n)
                .map(|i| {
                    0.3 + 0.02
                        * (2.0 * std::f64::consts::PI * 200.0 * i as f64 / 16_000.0).sin() as f32
                })
                .collect();
            let worst = condition(&sine)
                .iter()
                .zip(&condition_f64(&sine))
                .map(|(a, b)| (a - b).abs())
                .fold(0f32, f32::max);
            assert!(worst <= 2e-6, "sine n={n} worst={worst:e}");
        }
    }

    #[test]
    fn condition_extreme_amplitude_uses_f64_path() {
        let samples = lcg_samples(16000, 99, -1000.0, 1000.0);
        assert_eq!(condition(&samples), condition_f64(&samples));
        assert!(peak(&condition(&samples)) <= 0.951);
    }
    /// In-process conditioning benchmark (release):
    /// cargo test --release -p atlas-voice-sidecar bench_condition -- --ignored --nocapture
    /// Compare with rust/bench/bench_condition.py (NumPy reference).
    #[test]
    #[ignore]
    fn bench_condition() {
        for n in [
            4000usize, 8000, 16000, 16001, 32000, 47999, 48000, 80000, 160000, 960000,
        ] {
            let samples: Vec<f32> = (0..n)
                .map(|i| {
                    0.3 * (2.0 * std::f64::consts::PI * 200.0 * i as f64 / 16_000.0).sin() as f32
                })
                .collect();
            let reps = if n <= 16000 {
                500
            } else if n <= 80000 {
                200
            } else if n <= 160000 {
                100
            } else {
                20
            };
            let mut times = Vec::new();
            let mut checksum = 0f32;
            for _ in 0..reps {
                let start = std::time::Instant::now();
                let out = condition(&samples);
                times.push(start.elapsed().as_secs_f64() * 1000.0);
                checksum += out[out.len() / 2];
                super::recycle_f32(out);
            }
            times.sort_by(|a, b| a.partial_cmp(b).unwrap());
            println!(
                "n={n} total={} median_ms={:.3} min_ms={:.3} checksum={checksum:.4}",
                n + 2 * PAD_SAMPLES,
                times[times.len() / 2],
                times[0]
            );
        }
        // Varying lengths (plan-cache misses, like cumulative
        // partial-STT buffers): 200 distinct lengths around 1-2 s.
        let mut times = Vec::new();
        let mut checksum = 0f32;
        for i in 0..200usize {
            let n = 16_000 + (i * 997) % 16_000;
            let samples: Vec<f32> = (0..n)
                .map(|j| {
                    0.3 * (2.0 * std::f64::consts::PI * 200.0 * j as f64 / 16_000.0).sin() as f32
                })
                .collect();
            let start = std::time::Instant::now();
            let out = condition(&samples);
            times.push(start.elapsed().as_secs_f64() * 1000.0);
            checksum += out[out.len() / 2];
            super::recycle_f32(out);
        }
        times.sort_by(|a, b| a.partial_cmp(b).unwrap());
        println!(
            "varying_1_2s median_ms={:.3} min_ms={:.3} checksum={checksum:.4}",
            times[times.len() / 2],
            times[0]
        );
    }
}
