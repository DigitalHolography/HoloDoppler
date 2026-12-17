"""Phase motion magnification adapted from scripts/phase_evm.py.

Operate on the completed scalar sequence, before video quantization. Fourier
workspaces live in temporary files rather than occupying two full RAM stacks.
"""
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy import fft, ndimage, signal

from holodoppler.core.progress import check_cancelled


def phase_evm(frames, *, fps=30.0, alpha=5.0, progress_callback=None):
    """Magnify 0.5–3 Hz phase variations using five scales and four orientations.

    The rate is the output video's FPS, matching the original script. Short
    sequences use reduced filter padding; a single frame is returned unchanged.
    Rectangular and odd-sized frames retain their original dimensions.
    """
    frames = np.asarray(frames)
    if frames.ndim != 3 or min(frames.shape) < 1:
        raise ValueError("phase_evm requires a nonempty (time, height, width) stack")
    if not np.isfinite(fps) or fps <= 6:
        raise ValueError("phase_evm requires output_fps > 6 for its 0.5–3 Hz band")
    check_cancelled(progress_callback)
    count, height, width = frames.shape
    result = frames.astype(np.float32, copy=True)
    if count == 1 or alpha == 0:
        return result
    sos = signal.butter(2, [0.5, 3.0], btype="bandpass", fs=fps,
                        output="sos").astype(np.float32)
    with TemporaryDirectory(prefix="holodoppler_evm_") as directory:
        fourier = np.memmap(Path(directory) / "fourier.dat", mode="w+",
                            dtype=np.complex64, shape=frames.shape)
        delta = None
        try:
            delta = np.memmap(Path(directory) / "delta.dat", mode="w+",
                              dtype=np.complex64, shape=frames.shape)
            delta[:] = 0
            for start in range(0, count, 8):
                check_cancelled(progress_callback)
                fourier[start:start+8] = fft.fftshift(
                    fft.fft2(result[start:start+8], axes=(-2, -1), workers=4),
                    axes=(-2, -1))
            for base_center in (80, 40, 20, 10, 5):
                center = base_center * min(height, width) / 512
                size = int(np.ceil(4 * center + 8))
                size += size % 2
                ny, nx = min(size, height), min(size, width)
                y0, x0 = height // 2 - ny // 2, width // 2 - nx // 2
                region = (slice(y0, y0 + ny), slice(x0, x0 + nx))
                xx, yy = np.meshgrid(np.arange(nx, dtype=np.float32) - nx // 2,
                                     np.arange(ny, dtype=np.float32) - ny // 2)
                radius, theta = np.hypot(xx, yy), np.arctan2(yy, xx)
                log_radius = np.log2(np.maximum(radius, 1e-6) / center)
                radial = np.where(abs(log_radius) < 1,
                                  np.cos(np.pi / 2 * log_radius), 0).astype(np.float32)
                angles = np.arange(4) * np.pi / 4
                norm = np.sqrt(sum(np.cos(theta - angle)**6 for angle in angles))
                for angle in angles:
                    check_cancelled(progress_callback)
                    mask = (radial * np.maximum(np.cos(theta - angle), 0)**3 / norm).astype(np.float32)
                    coefficients = np.empty((count, ny, nx), np.complex64)
                    for start in range(0, count, 12):
                        check_cancelled(progress_callback)
                        coefficients[start:start+12] = fft.ifft2(fft.ifftshift(
                            fourier[start:start+12, region[0], region[1]] * mask,
                            axes=(-2, -1)), axes=(-2, -1), workers=4)
                    reference = np.exp(-1j * np.angle(coefficients.mean(axis=0))).astype(np.complex64)
                    phases = np.empty((count, ny, nx), np.float32)
                    for row in range(0, ny, 8):
                        check_cancelled(progress_callback)
                        phase = np.angle(coefficients[:, row:row+8] * reference[row:row+8])
                        phase = np.unwrap(phase.transpose(1, 2, 0).copy(), axis=-1)
                        phases[:, row:row+8] = signal.sosfiltfilt(
                            sos, phase, axis=-1, padlen=min(75, count - 1)).transpose(2, 0, 1)
                    for start in range(0, count, 12):
                        check_cancelled(progress_callback)
                        coefficient = coefficients[start:start+12]
                        weight = abs(coefficient)**2
                        denominator = ndimage.gaussian_filter(weight, (0, 1.3, 1.3), mode="reflect")
                        numerator = ndimage.gaussian_filter(phases[start:start+12] * weight,
                                                            (0, 1.3, 1.3), mode="reflect")
                        phase = numerator / (denominator + 1e-8)
                        change = 0.85 * np.tanh(alpha * phase / 0.85)
                        corrected = coefficient * (np.exp(1j * change) - 1)
                        delta[start:start+12, region[0], region[1]] += fft.fftshift(
                            fft.fft2(corrected, axes=(-2, -1), workers=4), axes=(-2, -1)) * mask
                    del coefficients, phases
            for start in range(0, count, 8):
                check_cancelled(progress_callback)
                result[start:start+8] += 2 * fft.ifft2(fft.ifftshift(
                    delta[start:start+8], axes=(-2, -1)), axes=(-2, -1), workers=4).real
        finally:
            # Windows cannot remove mapped files until their handles are closed.
            fourier._mmap.close()
            if delta is not None:
                delta._mmap.close()
    return result
