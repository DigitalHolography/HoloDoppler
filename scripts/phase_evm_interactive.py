"""Interactive phase-based video magnification (educational implementation).

Requires Python 3, numpy, scipy, FFmpeg and ffprobe on PATH.
Grayscale processing; audio is not copied. Use a constant-frame-rate video.
Scale size = spatial wavelength in pixels, not convolution kernel width.
Angles = spatial frequency direction, in degrees, modulo 180.
Image coordinate convention: 0 deg points right, 90 deg points down.
"""
from pathlib import Path
from fractions import Fraction
from tempfile import TemporaryDirectory
import json
import subprocess
import numpy as np
from scipy import fft, signal, ndimage


def ask(label, default, parse=str, valid=lambda x: True):
    while True:
        try:
            raw = input(f"{label} [{default}]: ").strip()
            value = parse(raw if raw else str(default))
            if valid(value):
                return value
        except (ValueError, TypeError):
            pass
        print("Invalid value. Please try again.")


def numbers(s):
    return [float(v) for v in s.replace(",", " ").split()]


def fmt(values):
    return ", ".join(f"{v:g}" for v in values)


def read_metadata(path):
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate",
        "-of", "json", str(path)
    ])
    stream = json.loads(data)["streams"][0]
    return int(stream["width"]), int(stream["height"]), Fraction(stream["avg_frame_rate"])


def radial_window(radius, wavelength):
    # A raised cosine in log-frequency; support = center/2 ... 2*center.
    # Frequency units are cycles/pixel, so center = 1/wavelength.
    distance = np.log2(np.maximum(radius, 1e-12) * wavelength)
    return np.where(np.abs(distance) < 1,
                    np.cos(np.pi * distance / 2), 0).astype(np.float32)


def crop_axis(length, maximum_frequency):
    # Keep a centered crop containing the radial filter support.
    half = int(np.ceil(length * maximum_frequency))
    if 2 * half + 1 >= length:
        return slice(0, length)
    return slice(length // 2 - half, length // 2 + half + 1)


def magnify_video(src, dst, wavelengths, angles, low, high, gain,
                  sigma, phase_limit, order, fps, width, height):
    with TemporaryDirectory(prefix="phase_evm_") as tmp:
        tmp = Path(tmp)
        raw = tmp / "frames.raw"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src),
                        "-map", "0:v:0", "-an", "-fps_mode", "passthrough",
                        "-f", "rawvideo", "-pix_fmt", "gray", str(raw)], check=True)
        frame_bytes = width * height
        size = raw.stat().st_size
        if size % frame_bytes or size < 8 * frame_bytes:
            raise ValueError("Video must contain at least eight complete frames.")
        T = size // frame_bytes
        dims = (T, height, width)
        frames = np.memmap(raw, mode="r", dtype=np.uint8, shape=dims)
        F = np.memmap(tmp / "spectra.dat", mode="w+", dtype=np.complex64, shape=dims)
        D = np.memmap(tmp / "delta.dat", mode="w+", dtype=np.complex64, shape=dims)
        D[:] = 0
        workers = 4
        batch = 8
        print(f"Processing {T} frames at {float(fps):g} fps; {width} x {height}.")
        if T / float(fps) * low < 3:
            print("Warning: clip spans fewer than three cycles at the low cutoff; filter edge effects may be significant.")
        for t in range(0, T, batch):
            F[t:t+batch] = fft.fftshift(
                fft.fft2(frames[t:t+batch].astype(np.float32),
                         axes=(-2,-1), workers=workers), axes=(-2,-1))

        sos = signal.butter(order, [low, high], btype="bandpass",
                            fs=float(fps), output="sos").astype(np.float32)
        # Adapt padding to clip length (short clips are less reliable).
        pad = min(T-1, max(75, 3 * (2 * order + 1)))
        fy = fft.fftshift(fft.fftfreq(height)).astype(np.float32)
        fx = fft.fftshift(fft.fftfreq(width)).astype(np.float32)
        angles_rad = np.deg2rad(angles)
        for wavelength in wavelengths:
            ys = crop_axis(height, 2 / wavelength)
            xs = crop_axis(width, 2 / wavelength)
            xx, yy = np.meshgrid(fx[xs], fy[ys])
            radius = np.hypot(xx, yy)
            theta = np.arctan2(yy, xx)
            radial = radial_window(radius, wavelength)
            # If user-defined bands overlap, avoid double-counting energy.
            radial_norm = np.sqrt(sum(radial_window(radius, w)**2 for w in wavelengths))
            radial /= np.maximum(radial_norm, 1)
            # Exclude aliased Nyquist axes from analytic bands.
            radial[(np.abs(xx) >= .5) | (np.abs(yy) >= .5)] = 0
            angular_norm = np.sqrt(sum(np.cos(theta-a)**6 for a in angles_rad))
            # Floor at 1 so gaps in angle coverage are not artificially boosted.
            angular_norm = np.maximum(angular_norm, 1)
            h, w = radial.shape
            for angle, a in zip(angles, angles_rad):
                print(f"Scale {wavelength:g} px | angle {angle:g} deg", flush=True)
                # Analytic oriented band: one frequency half-plane.
                mask = (radial * np.maximum(np.cos(theta-a), 0)**3
                        / angular_norm).astype(np.float32)
                if not np.any(mask):
                    continue
                C = np.empty((T, h, w), np.complex64)
                for t in range(0, T, batch):
                    C[t:t+batch] = fft.ifft2(fft.ifftshift(
                        F[t:t+batch, ys, xs] * mask, axes=(-2,-1)),
                        axes=(-2,-1), workers=workers)

                # Relative local phase, unwrapped in time, then bandpass filtered.
                ref = np.exp(-1j*np.angle(C.mean(axis=0))).astype(np.complex64)
                B = np.empty((T,h,w),np.float32)
                for r in range(0,h,8):
                    phase = np.angle(C[:,r:r+8] * ref[r:r+8])
                    phase = np.unwrap(phase.transpose(1,2,0).copy(), axis=-1)
                    filtered = signal.sosfiltfilt(sos,phase,axis=-1,padlen=pad)
                    B[:,r:r+8] = filtered.transpose(2,0,1)

                # Add bounded phase perturbation; retain coefficient amplitude.
                for t in range(0,T,batch):
                    c = C[t:t+batch]
                    weights = np.abs(c)**2
                    num = ndimage.gaussian_filter(
                        B[t:t+batch]*weights,(0,sigma,sigma),mode="reflect")
                    den = ndimage.gaussian_filter(
                        weights,(0,sigma,sigma),mode="reflect")
                    phase = num / (den + 1e-8)
                    shift = phase_limit * np.tanh(gain*phase/phase_limit)
                    difference = c * (np.exp(1j*shift)-1)
                    D[t:t+batch,ys,xs] += fft.fftshift(
                        fft.fft2(difference,axes=(-2,-1),workers=workers),
                        axes=(-2,-1)) * mask
                del C, B

        # Real reconstruction adds the conjugate negative-frequency half.
        # Original frequencies not altered by the selected bands are preserved.
        pix = "yuv420p" if width % 2 == height % 2 == 0 else "yuv444p"
        cmd = ["ffmpeg","-v","error","-y","-f","rawvideo","-pix_fmt","gray",
               "-s",f"{width}x{height}","-r",str(fps),"-i","-",
               "-c:v","libx264","-preset","fast","-crf","15","-pix_fmt",pix,
               "-movflags","+faststart",str(dst)]
        enc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        try:
            for t in range(0,T,batch):
                delta = 2*fft.ifft2(fft.ifftshift(D[t:t+batch],axes=(-2,-1)),
                                    axes=(-2,-1),workers=workers).real
                result = np.rint(frames[t:t+batch].astype(np.float32)+delta)
                enc.stdin.write(result.clip(0,255).astype(np.uint8).tobytes())
        finally:
            enc.stdin.close()
            status = enc.wait()
        if status:
            raise RuntimeError(f"FFmpeg encoding failed (exit code {status}).")
        del frames, F, D
    print(f"Saved: {dst}")


def main():
    src = Path(ask("Input video", "moment0ff(2).avi",
                   lambda s: s.strip('"'), lambda s: Path(s).is_file()))
    width, height, fps = read_metadata(src)
    if fps <= 0:
        raise ValueError("Could not detect the video frame rate.")
    print(f"Detected {width} x {height}, {float(fps):g} fps.")
    dst = Path(ask("Output MP4", f"{src.stem}_evm.mp4",
                   lambda s: s.strip('"'),
                   lambda s: Path(s).suffix.lower()==".mp4"
                   and Path(s).resolve()!=src.resolve()
                   and Path(s).parent.is_dir()))
    if dst.exists() and ask("Output exists. Overwrite? (y/n)", "n",
                            str.lower, lambda s:s in ("y","n")) != "y":
        return

    n_scales = ask("Number of spatial scales", 5, int, lambda n: 1 <= n <= 16)
    # Sensible octave spacing; same default as previous video (6.4...102.4 px).
    start = min(6.4, max(2.1, min(width,height)/5))
    defaults = [start * 2**k for k in range(n_scales)]
    wavelengths = ask(
        f"Enter {n_scales} spatial wavelengths in pixels (comma-separated)",
        fmt(defaults), numbers,
        lambda a: len(a)==n_scales and all(np.isfinite(a)) and min(a)>=2
        and len(set(a))==n_scales)
    n_ori = ask("Number of orientations", 4, int, lambda n: 1 <= n <= 32)
    angles = ask(f"Enter {n_ori} angles in degrees (comma-separated)",
                 fmt(np.arange(n_ori)*180/n_ori), numbers,
                 lambda a: len(a)==n_ori and all(np.isfinite(a))
                 and len(set(round(x%180,8) for x in a))==n_ori)
    angles = [a % 180 for a in angles]
    nyquist = float(fps)/2
    default_low = min(.5, nyquist/4)
    default_high = min(3., nyquist*.8)
    band = ask(f"Temporal frequency range in Hz (min, max; Nyquist {nyquist:g})",
               fmt([default_low,default_high]), numbers,
               lambda a: len(a)==2 and 0<a[0]<a[1]<nyquist)
    gain = ask("Phase amplification gain alpha", 10, float,
               lambda a: np.isfinite(a) and a>=0)
    sigma = ask("Spatial smoothing sigma (subband pixels)", 1.3, float,
                lambda a: np.isfinite(a) and a>=0)
    limit = ask("Maximum phase shift (radians)", .85, float,
                lambda a: np.isfinite(a) and a>0)
    order = ask("Temporal Butterworth filter order",2,int,lambda a:1<=a<=8)
    print("Selected wavelengths:", fmt(wavelengths), "px")
    print("Selected angles:",fmt(angles),"degrees")
    print("Temporal passband:",fmt(band),"Hz")
    print("Note: grayscale output, no audio; the phase shift is limited, so the nominal gain is not a calibrated displacement multiplier.")
    magnify_video(src,dst,wavelengths,angles,*band,gain,sigma,limit,order,
                  fps,width,height)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, subprocess.CalledProcessError, FileNotFoundError) as e:
        raise SystemExit(f"Error: {e}")
