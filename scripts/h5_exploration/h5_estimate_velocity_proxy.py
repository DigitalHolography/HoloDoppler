"""Estimate velocity proxies directly from time-dependent H5 spectrograms.

Edit the constants below and run this file without arguments. Figures and a
self-contained plotting snapshot are saved under outputs/estimators. Exports use
<figure>/<mask>/<figure>.png and .eps, with combined overlays under all_masks.
The full resolution combined overlay uses EyeFlow Neighbors colormaps and is
exported as an RGB PNG at its native pixel size, without annotations or EPS. Moments
use saved power units: frequency-binned power is not expanded back into raw
FFT bins. Frequencies are bin centers, so moments/band edges are approximate
at the saved frequency resolution. Cached contrasts remain in Hz; plots use v = C * wavelength * contrast
with C = 10, expressed in mm/s (article Eq. 7, arXiv:2611.23599).
Matching estimator bands and phase results are reused automatically. Systole
is the first third of each complete upstroke-to-upstroke cycle; diastole is
the remainder. Upstrokes require a derivative peak of at least 60000 Hz/s.
Phase spectra average saved power over each ROI and its selected phase frames,
and plot power on a logarithmic axis. Sweep figures use ROI columns and frequency colorbars.
PLOT_ONLY or --plots_only regenerates cached figures without opening recording or mask files.
The full resolution combined overlay caches original masks; older snapshots
need access to those mask files once to add this figure.
NOISE_FREQUENCY_RANGE_HZ excludes low <= |f| < high from velocity proxies only,
including sweep traces. Set it to None to retain all bins. Other estimators and
phase power spectra retain their original frequency selections.
"""

from pathlib import Path
import json
import hashlib

import h5py
import numpy as np
from PIL import Image
from tqdm.auto import tqdm

# RECORDING_PATH = Path(r"V:\261214_AUZ\261209_AUZ_OD_Ruffier_1.cine")
# MASK_PATHS = [
#     Path(r"V:\261214_AUZ\masksRuffier\mask_retinal_arteries.png"),
#     Path(r"V:\261214_AUZ\masksRuffier\mask_retinal_veins.png"),
#     Path(r"V:\261214_AUZ\masksRuffier\mask_choroidal_arteries.png"),
# ]
RECORDING_PATH = Path(r"V:\261214_AUZ\261209_AUZ_OD_1.cine")
MASK_PATHS = [
    Path(r"V:\261214_AUZ\masks\mask_retinal_arteries.png"),
    Path(r"V:\261214_AUZ\masks\mask_retinal_veins.png"),
    Path(r"V:\261214_AUZ\masks\mask_choroidal_arteries.png"),
]
ROI_LABELS = ['retinal_arteries', 'retinal_veins', 'choroidal_arteries']
ROI_COLORS = ['#FF0000', '#0000FF', '#FFFF00']  # Arteries, veins, choroid.
NEIGHBOR_COLOR = '#00FF00'
FREQUENCY_BANDS_HZ = [(3000, 6000), (6000, 10000), (6000, 18500), (6000, 37000), (6000, 50000), (6000, 75000)]
NOISE_FREQUENCY_RANGE_HZ = (50000, 60000)  # None disables noise-bin exclusion.
INPAINT_RADIUS = 3.0
OUTPUT_DIR = Path(__file__).resolve().parents[2] / 'outputs' / 'estimators'
RESULTS_FILENAME = 'estimator_results.h5'
FIGURE_FORMATS = ('png', 'eps')
FIGURE_DPI = 200
SHOW_FIGURES = False
SHOW_PROGRESS = True
PLOT_ONLY = False
UPPER_SWEEP_F1_HZ = 6000
UPPER_SWEEP_F2_HZ = list(range(10000, 80000, 5000))
LOWER_SWEEP_F2_HZ = 75000
LOWER_SWEEP_F1_HZ = list(range(5000, 70000, 5000))
PHASE_ROI_LABEL = 'retinal_arteries'
PHASE_SMOOTHING_SECONDS = 0.08
PHASE_POLYNOMIAL_ORDER = 3
PHASE_MIN_PEAK_DISTANCE_SECONDS = 0.4
PHASE_PROMINENCE_FRACTION = 0.15
PHASE_MIN_DERIVATIVE_HZ_PER_SECOND = 60000
SYSTOLE_CYCLE_FRACTION = 1 / 3
VELOCITY_SCALING_C = 10
DEFAULT_WAVELENGTH_M = 852e-9
GOLDEN_RATIO = (1 + np.sqrt(5)) / 2
FIGURE_WIDTH_INCHES = 10


try:
    from scripts.h5_exploration.h5_compare_recording_moments import (
        resolve_h5, validate_bands, roi_means, estimator_maps,
        inpaint_estimator, signed_quadratic_difference,
        _write_result_node, _read_result_node,
    )
    from scripts.h5_exploration.h5_spectra_normalization import effective_sampling_frequency
except ModuleNotFoundError:
    from h5_compare_recording_moments import (
        resolve_h5, validate_bands, roi_means, estimator_maps,
        inpaint_estimator, signed_quadratic_difference,
        _write_result_node, _read_result_node,
    )
    from h5_spectra_normalization import effective_sampling_frequency


def positive_integer(value, name):
    number = float(value)
    if not np.isfinite(number) or number <= 0 or number != int(number):
        raise ValueError(f'{name} must be a positive integer.')
    return int(number)


def frequency_axis(parameters, nf, bands):
    """Replay the pipeline's concatenate/reshape/mean frequency layout exactly."""
    validate_bands(bands)
    fs, _ = effective_sampling_frequency(parameters)
    fft_length = positive_integer(parameters.get('welch_batch_size', 32)
        if parameters.get('welch_enabled', False) else parameters['batch_size'], 'FFT length')
    binning = positive_integer(parameters.get('spectrogram_frequency_binning', 4),
                               'spectrogram_frequency_binning')
    start = float(parameters.get('spectrogram_frequency_start', 0.0))
    end = float(parameters.get('spectrogram_frequency_end', 0.5))
    if not np.isfinite([start, end]).all() or not 0 <= start < end <= .5:
        raise ValueError('Saved spectrogram frequency bounds must satisfy 0 <= start < end <= 0.5.')
    raw = np.fft.fftfreq(fft_length, d=1 / fft_length).round() * fs / fft_length
    indices = np.concatenate((np.arange(int(fft_length * end)),
                              np.arange(int(fft_length * start) + fft_length // 2, fft_length)))
    if not len(indices) or len(indices) % binning or len(indices) // binning != nf:
        raise ValueError('Spectrogram NF does not match FFT length, cropping, and frequency binning metadata.')
    groups = raw[indices].reshape(nf, binning)
    # Absolute centers also handle a saved bin spanning the FFT sign boundary.
    centers = np.abs(groups).mean(axis=1)
    retained = np.zeros(fft_length, dtype=bool)
    retained[indices] = True
    selections = []
    for low, high in bands:
        wanted = (np.abs(raw) >= low) & (np.abs(raw) < high)
        if high > fs / 2 or np.any(wanted & ~retained):
            raise ValueError(f'Band {low:g}-{high:g} Hz exceeds saved frequency coverage.')
        selected = (centers >= low) & (centers < high) & (centers > 0)
        if not selected.any():
            raise ValueError(f'Band {low:g}-{high:g} Hz contains no saved frequency bins.')
        selections.append(selected)
    return centers, np.asarray(selections), fs, fs / fft_length * binning


def resized_mask(path, shape):
    with Image.open(path) as image:
        if image.format != 'PNG':
            raise ValueError(f'Mask must be PNG: {path}')
        binary = np.any(np.asarray(image.convert('RGB')) > 0, axis=-1)
    mask = np.asarray(Image.fromarray(binary).resize(
        (shape[1], shape[0]), resample=Image.Resampling.NEAREST), dtype=bool)
    if not mask.any():
        raise ValueError(f'Mask ROI is empty after resizing: {path}')
    return mask


def time_axis(parameters, nt):
    stride = parameters.get('output_frame_stride', parameters.get('batch_stride'))
    fs = parameters.get('sampling_freq')
    timed = all(isinstance(value, (int, float)) and np.isfinite(value) and value > 0
                for value in (stride, fs))
    return np.arange(nt, dtype=float) * (stride / fs if timed else 1), timed


def finite_mean(total, count):
    result = np.full(total.shape, np.nan)
    np.divide(total, count, out=result, where=count > 0)
    return result


def noise_frequency_range(value):
    """Normalize an optional half-open range of absolute frequencies in Hz."""
    if value is None:
        return None
    bounds = np.asarray(value, dtype=float)
    if bounds.shape != (2,) or not np.isfinite(bounds).all() or not 0 <= bounds[0] < bounds[1]:
        raise ValueError('Noise frequency range must satisfy 0 <= low < high with finite bounds.')
    return tuple(map(float, bounds))


def compute_results(recording, mask_paths, labels, colors, bands, radius, progress=True,
                    velocity_only=False, noise_frequency_range_hz=None):
    noise_range = noise_frequency_range(noise_frequency_range_hz)
    if not mask_paths or len(mask_paths) != len(labels) or len(colors) != len(labels):
        raise ValueError('Supply one label and color for each ROI mask.')
    if not np.isfinite(radius) or radius <= 0:
        raise ValueError('Inpainting radius must be finite and positive.')
    path = resolve_h5(recording)
    with h5py.File(path, 'r') as handle:
        if 'spectrograms' not in handle or 'HD_parameters' not in handle:
            raise ValueError('H5 must contain /spectrograms and /HD_parameters.')
        parameters = json.loads(handle['HD_parameters'][()])
        data = handle['spectrograms']
        if data.ndim != 4 or any(size == 0 for size in data.shape):
            raise ValueError('/spectrograms must have nonempty shape (NT, NF, NY, NX).')
        if not np.issubdtype(data.dtype, np.number) or np.issubdtype(data.dtype, np.complexfloating):
            raise ValueError('/spectrograms must contain real power values.')
        nt, nf, ny, nx = data.shape
        frequencies, selections, fs, resolution = frequency_axis(parameters, nf, bands)
        velocity_selections = selections.copy()
        if noise_range is not None:
            low, high = noise_range
            velocity_selections &= ~((frequencies >= low) & (frequencies < high))
        print(f'Spectrograms: {data.shape}; frequency resolution {resolution:g} Hz', flush=True)
        masks = np.asarray([resized_mask(path, (ny, nx)) for path in mask_paths])
        union = masks.any(axis=0)
        names = ('velocity_proxy',) if velocity_only else (
            'moment_0', 'sigma_proxy', 'sigma_background', 'velocity_proxy')
        traces = {name: np.full((len(bands), len(masks), nt), np.nan) for name in names}
        totals = {} if velocity_only else {name: np.zeros((len(bands), ny, nx)) for name in names}
        counts = {name: np.zeros((len(bands), ny, nx), dtype=np.int64) for name in totals}
        for t in tqdm(range(nt), desc='Estimate spectrogram velocity', unit='frame', disable=not progress):
            # One disk read per time sample, shared across every requested band.
            spectrum = np.asarray(data[t], dtype=np.float64)
            for b, selected in enumerate(selections):
                if velocity_only:
                    selected = velocity_selections[b]
                power = spectrum[selected]
                m0 = power.sum(axis=0, dtype=np.float64)
                m2 = np.einsum('f,fyx->yx', frequencies[selected] ** 2, power)
                sigma = estimator_maps({0: m0, 2: m2}, {'sigma_proxy'})['sigma_proxy']
                background = inpaint_estimator(sigma, union, radius)
                maps = dict(moment_0=m0, sigma_proxy=sigma, sigma_background=background,
                            velocity_proxy=signed_quadratic_difference(sigma, background))
                if not np.array_equal(selected, velocity_selections[b]):
                    # Preserve the exported moments/broadening; filter only the
                    # moments feeding velocity and its inpainted background.
                    velocity_power = spectrum[velocity_selections[b]]
                    velocity_m0 = velocity_power.sum(axis=0, dtype=np.float64)
                    velocity_m2 = np.einsum('f,fyx->yx',
                        frequencies[velocity_selections[b]] ** 2, velocity_power)
                    velocity_sigma = estimator_maps(
                        {0: velocity_m0, 2: velocity_m2}, {'sigma_proxy'})['sigma_proxy']
                    velocity_background = inpaint_estimator(velocity_sigma, union, radius)
                    maps['velocity_proxy'] = signed_quadratic_difference(velocity_sigma, velocity_background)
                for name, image in maps.items():
                    if name not in names:
                        continue
                    traces[name][b, :, t] = roi_means(image, masks)
                    if velocity_only:
                        continue
                    finite = np.isfinite(image)
                    totals[name][b] += np.where(finite, image, 0)
                    counts[name][b] += finite
        time, timed = time_axis(parameters, nt)
    return dict(source=str(path), parameters=parameters, bands=np.asarray(bands),
                roi_labels=list(labels), roi_colors=list(colors), masks=masks,
                mask_paths=[str(path) for path in mask_paths], inpaint_radius=radius,
                noise_frequency_range_hz=noise_range,
                frequencies_hz=frequencies, selections=selections, fs_eff=fs,
                frequency_resolution_hz=resolution, time=time, timed=timed, traces=traces,
                mean_maps={name: finite_mean(totals[name], counts[name]) for name in totals})


def save_results(path, results):
    """Atomically replace the snapshot only after the complete file is written."""
    import os
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.h5', delete=False) as file:
            temporary = Path(file.name)
        with h5py.File(temporary, 'w') as handle:
            handle.attrs['velocity_proxy_version'] = 1
            _write_result_node(handle, 'results', results)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def load_results(path):
    with h5py.File(path, 'r') as handle:
        if handle.attrs.get('velocity_proxy_version') != 1:
            raise ValueError('Unsupported velocity proxy results format.')
        results = _read_result_node(handle['results'])
    for section in ('traces', 'mean_maps'):
        if 'band_power' in results[section]:
            results[section]['moment_0'] = results[section].pop('band_power')
    return results


def input_identity(recording, mask_paths, labels, radius, noise_frequency_range_hz=None):
    """Stat the large source, hash small masks, and include processing metadata."""
    path = resolve_h5(recording).resolve()
    stat = path.stat()
    with h5py.File(path, 'r') as handle:
        parameters = json.loads(handle['HD_parameters'][()])
        shape = tuple(handle['spectrograms'].shape)
    identity = dict(source=str(path), size=stat.st_size, modified_ns=stat.st_mtime_ns,
                    parameters=parameters, shape=shape, labels=list(labels), radius=radius,
                    masks=[dict(path=str(Path(p).resolve()),
                                sha256=hashlib.sha256(Path(p).read_bytes()).hexdigest())
                           for p in mask_paths], algorithm=3)
    noise_range = noise_frequency_range(noise_frequency_range_hz)
    if noise_range is not None:
        identity['noise_frequency_range_hz'] = noise_range
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return fingerprint, identity


def band_list(bands):
    return [tuple(map(float, band)) for band in bands]


def sweep_definitions():
    upper = [(UPPER_SWEEP_F1_HZ, high) for high in UPPER_SWEEP_F2_HZ]
    lower = [(low, LOWER_SWEEP_F2_HZ) for low in LOWER_SWEEP_F1_HZ]
    validate_bands(upper)
    validate_bands(lower)
    return dict(upper=upper, lower=lower)


def prepare_estimators(snapshot):
    """Reuse valid band results; read each missing set in a single streaming pass."""
    if not MASK_PATHS or len(MASK_PATHS) != len(ROI_LABELS) or len(ROI_COLORS) != len(ROI_LABELS):
        raise ValueError('Supply one label and color for each ROI mask.')
    noise_range = noise_frequency_range(NOISE_FREQUENCY_RANGE_HZ)
    fingerprint, identity = input_identity(RECORDING_PATH, MASK_PATHS, ROI_LABELS, INPAINT_RADIUS,
                                           noise_range)
    cached = load_results(snapshot) if Path(snapshot).is_file() else None
    if cached is not None and cached.get('input_fingerprint') != fingerprint:
        print('Inputs changed; recomputing estimators.', flush=True)
        cached = None
    primary = list(dict.fromkeys(band_list(FREQUENCY_BANDS_HZ)))
    validate_bands(primary)
    old_bands = band_list(cached['bands']) if cached is not None else []
    missing = [band for band in primary if band not in old_bands]
    fresh = compute_results(RECORDING_PATH, MASK_PATHS, ROI_LABELS, ROI_COLORS,
                            missing, INPAINT_RADIUS, SHOW_PROGRESS,
                            noise_frequency_range_hz=noise_range) if missing else None
    base = fresh if fresh is not None else cached
    results = {key: value for key, value in base.items()
               if key not in ('traces', 'mean_maps', 'phase', 'sweeps', 'sweep_cache')}
    results['bands'] = np.asarray(primary)
    results['roi_colors'] = list(ROI_COLORS)
    results['mask_paths'] = [str(p) for p in MASK_PATHS]
    results['traces'], results['mean_maps'] = {}, {}
    sources = [(cached, old_bands), (fresh, missing)]
    for section in ('traces', 'mean_maps'):
        for name in base[section]:
            results[section][name] = np.asarray([
                next(payload[section][name][bands.index(band)]
                     for payload, bands in sources if payload is not None and band in bands)
                for band in primary])
    results['selections'] = frequency_axis(identity['parameters'], identity['shape'][1], primary)[1]
    definitions = sweep_definitions()
    requested = list(dict.fromkeys(band_list(definitions['upper'] + definitions['lower'])))
    bank = {}
    if cached is not None:
        bank.update(cached.get('sweep_cache', {}))
    # Primary traces are also usable by sweep figures without any recomputation.
    for payload, bands in sources + [(results, primary)]:
        if payload is not None:
            for i, band in enumerate(bands):
                bank[json.dumps(band)] = payload['traces']['velocity_proxy'][i]
    absent = [band for band in requested if json.dumps(band) not in bank]
    if absent:
        extra = compute_results(RECORDING_PATH, MASK_PATHS, ROI_LABELS, ROI_COLORS,
                                absent, INPAINT_RADIUS, SHOW_PROGRESS, velocity_only=True,
                                noise_frequency_range_hz=noise_range)
        for band, values in zip(absent, extra['traces']['velocity_proxy']):
            bank[json.dumps(band)] = values
    else:
        print('Using cached velocity sweep traces.', flush=True)
    results['sweep_cache'] = bank
    results['sweeps'] = {
        name: dict(bands=np.asarray(bands),
                   values=np.asarray([bank[json.dumps(tuple(map(float, band)))] for band in bands]))
        for name, bands in definitions.items()}
    results['input_fingerprint'] = fingerprint
    if cached is not None and 'phase' in cached and old_bands == primary:
        results['phase'] = cached['phase']
    prepare_mask_background(results)
    prepare_full_resolution_masks(results)
    save_results(snapshot, results)  # Keep the expensive first pass if phase processing is interrupted.
    return results


def phase_settings():
    values = (PHASE_SMOOTHING_SECONDS, PHASE_MIN_PEAK_DISTANCE_SECONDS,
              PHASE_PROMINENCE_FRACTION, SYSTOLE_CYCLE_FRACTION,
              PHASE_MIN_DERIVATIVE_HZ_PER_SECOND)
    if not np.isfinite(values).all() or min(values) <= 0 or SYSTOLE_CYCLE_FRACTION >= 1:
        raise ValueError('Phase parameters must be finite and positive; systole fraction must be below 1.')
    return dict(roi=PHASE_ROI_LABEL, smoothing_seconds=PHASE_SMOOTHING_SECONDS,
                polynomial_order=positive_integer(PHASE_POLYNOMIAL_ORDER, 'phase polynomial order'),
                min_distance_seconds=PHASE_MIN_PEAK_DISTANCE_SECONDS,
                prominence_fraction=PHASE_PROMINENCE_FRACTION, systole_fraction=SYSTOLE_CYCLE_FRACTION,
                min_derivative_hz_per_second=PHASE_MIN_DERIVATIVE_HZ_PER_SECOND)


def detect_phases(results, settings):
    from scipy.signal import find_peaks, savgol_filter

    bands = band_list(results['bands'])
    reference = max(range(len(bands)), key=lambda i: (bands[i][1] - bands[i][0], bands[i][1]))
    time = results['time']
    nt = len(time)
    phase = dict(settings=settings, reference_band=np.asarray(bands[reference]),
                 smoothed=np.full(nt, np.nan), derivative=np.full(nt, np.nan),
                 systole_mask=np.zeros(nt, bool), diastole_mask=np.zeros(nt, bool),
                 peak_indices=np.array([], dtype=int), peak_times=np.array([], dtype=float),
                 status='No complete cycles', raw=np.full(nt, np.nan))
    if settings['roi'] not in results['roi_labels']:
        phase['status'] = f"ROI unavailable: {settings['roi']}"
        return phase
    roi = results['roi_labels'].index(settings['roi'])
    raw = results['traces']['velocity_proxy'][reference, roi]
    phase['raw'] = raw.copy()
    if not results['timed'] or nt < 3 or not np.isfinite(time).all() or np.any(np.diff(time) <= 0):
        phase['status'] = 'Valid elapsed timing and at least three samples are required'
        return phase
    dt = np.median(np.diff(time))
    if not np.allclose(np.diff(time), dt):
        phase['status'] = 'Phase detection requires uniformly spaced samples'
        return phase
    window = max(settings['polynomial_order'] + 2, int(round(settings['smoothing_seconds'] / dt)))
    window += 1 - window % 2
    distance = max(1, int(np.ceil(settings['min_distance_seconds'] / dt)))
    finite = np.isfinite(raw)
    edges = np.diff(np.r_[False, finite, False].astype(int))
    segments = list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))
    for start, stop in segments:
        if stop - start < window:
            continue
        smooth = savgol_filter(raw[start:stop], window, settings['polynomial_order'])
        phase['smoothed'][start:stop] = smooth
        # A constant trace should not acquire peaks from floating-point filter noise.
        constant = np.ptp(raw[start:stop]) <= np.finfo(float).eps * max(1, np.max(np.abs(raw[start:stop]))) * 16
        phase['derivative'][start:stop] = 0 if constant else np.gradient(smooth, time[start:stop])
    derivative = phase['derivative']
    valid = derivative[np.isfinite(derivative)]
    if valid.size == 0 or np.ptp(valid) == 0:
        phase['status'] = 'Insufficient finite variation for upstroke detection'
        return phase
    prominence = settings['prominence_fraction'] * np.ptp(valid)
    all_peaks = []
    for start, stop in segments:
        if not np.isfinite(derivative[start:stop]).all():
            continue
        peaks, _ = find_peaks(derivative[start:stop], distance=distance, prominence=prominence,
                             height=settings['min_derivative_hz_per_second'])
        peaks = peaks[derivative[start + peaks] > 0] + start
        all_peaks.extend(peaks)
        for left, right in zip(peaks[:-1], peaks[1:]):
            split_time = time[left] + settings['systole_fraction'] * (time[right] - time[left])
            indices = np.arange(left, right)
            systole = time[indices] < split_time
            phase['systole_mask'][indices[systole]] = True
            phase['diastole_mask'][indices[~systole]] = True
    phase['peak_indices'] = np.asarray(all_peaks, dtype=int)
    phase['peak_times'] = time[phase['peak_indices']]
    if phase['systole_mask'].any() and phase['diastole_mask'].any():
        phase['status'] = 'ok'
    return phase


def compute_phase_spectra(results, phase, progress=True):
    """Average saved power over ROI pixels and phase frames at each |f| center.

    Saved bins with the same absolute center are averaged together, preserving
    saved power units rather than summing the positive and negative sides.
    """
    frequencies, groups = np.unique(results['frequencies_hz'], return_inverse=True)
    shape = (len(results['masks']), len(frequencies))
    totals = {name: np.zeros(shape) for name in ('systole', 'diastole')}
    counts = {name: np.zeros(shape, dtype=np.int64) for name in totals}
    selected_time = phase['systole_mask'] | phase['diastole_mask']
    with h5py.File(results['source'], 'r') as handle:
        data = handle['spectrograms']
        if data.shape != (len(selected_time), len(groups), *results['masks'].shape[-2:]):
            raise ValueError('Spectrogram dimensions changed since estimator computation.')
        for t in tqdm(np.flatnonzero(selected_time), desc='Phase ROI spectra', unit='frame', disable=not progress):
            spectrum = np.asarray(data[t], dtype=np.float64)
            name = 'systole' if phase['systole_mask'][t] else 'diastole'
            for r, mask in enumerate(results['masks']):
                power = spectrum[:, mask]
                valid = np.isfinite(power)
                np.add.at(totals[name][r], groups, np.where(valid, power, 0).sum(axis=1))
                np.add.at(counts[name][r], groups, valid.sum(axis=1))
    phase['frequencies_hz'] = frequencies
    phase['mean_spectra'] = {name: finite_mean(totals[name], counts[name]) for name in totals}


def prepare_phases(results):
    settings = phase_settings()
    signature = hashlib.sha256(json.dumps(dict(settings=settings,
        bands=results['bands'].tolist(), inputs=results['input_fingerprint'],
        phase_spectra_version=1), sort_keys=True).encode()).hexdigest()
    if results.get('phase', {}).get('fingerprint') == signature:
        print('Using cached phase analysis.', flush=True)
        return
    phase = detect_phases(results, settings)
    if phase['status'] == 'ok':
        compute_phase_spectra(results, phase, SHOW_PROGRESS)
    else:
        print(f"Phase spectra omitted: {phase['status']}", flush=True)
    phase['fingerprint'] = signature
    results['phase'] = phase


def configure_plot_style():
    import matplotlib as mpl

    mpl.rcParams.update({
        'font.family': 'serif', 'font.serif': ['STIX Two Text', 'STIXGeneral', 'DejaVu Serif'],
        'mathtext.fontset': 'stix', 'font.size': 11, 'axes.titlesize': 12,
        'axes.labelsize': 12, 'figure.titlesize': 14, 'axes.spines.top': False,
        'axes.spines.right': False, 'axes.linewidth': 0.8, 'lines.linewidth': 1.6,
        'grid.alpha': 1, 'grid.color': '#DDDDDD', 'grid.linewidth': 0.6,
        'savefig.facecolor': 'white', 'figure.max_open_warning': 0,
        'ps.fonttype': 42, 'pdf.fonttype': 42,
    })


def velocity_scale(results):
    """Article Eq. 7: C lambda Delta-sigma; convert metres/s to mm/s.

    https://arxiv.org/html/2611.23599v1 (C = 10, vacuum wavelength).
    Keep the cached data and phase derivative threshold in Hz and Hz/s.
    """
    wavelength = float(results.get('parameters', {}).get('wavelength', DEFAULT_WAVELENGTH_M))
    if not np.isfinite(wavelength) or wavelength <= 0:
        raise ValueError('Wavelength must be finite and positive, in metres.')
    return VELOCITY_SCALING_C * wavelength * 1000


def mask_folder(label):
    import re

    name = re.sub(r'[^\w.-]+', '_', str(label)).strip(' .')
    if not name or name in ('.', '..'):
        raise ValueError(f'Invalid mask label: {label!r}')
    return name


def prepare_mask_background(results):
    """Cache the optional /moment0ff time mean, without loading its full stack."""
    if 'mask_background' in results:
        return
    with h5py.File(results['source'], 'r') as handle:
        if 'moment0ff' not in handle:
            return
        data = handle['moment0ff']
        if data.ndim not in (2, 3) or not all(data.shape) or data.dtype.kind not in 'biuf':
            raise ValueError('/moment0ff must be a nonempty real image or (NT, NY, NX) stack.')
        if data.ndim == 2:
            mean = np.asarray(data, dtype=float)
        else:
            total = np.zeros(data.shape[-2:])
            count = np.zeros(data.shape[-2:], dtype=np.int64)
            for frame in tqdm(data, desc='Average moment0ff', disable=not SHOW_PROGRESS):
                valid = np.isfinite(frame)
                total += np.where(valid, frame, 0)
                count += valid
            mean = finite_mean(total, count)
    results['mask_background'] = mean


def inpainting_neighborhood(masks, radius):
    """Original finite-support candidate band around the union, in estimator pixels.

    Telea progressively propagates from this outside band into the masked union;
    it does not use a separate neighborhood at crossings between masks.
    """
    from scipy.ndimage import binary_dilation

    radius = min(100, max(1, int(round(radius))))  # OpenCV rounds and clamps this radius.
    yy, xx = np.mgrid[-radius:radius + 1, -radius:radius + 1]
    union = np.any(masks, axis=0)
    return binary_dilation(union, structure=xx ** 2 + yy ** 2 <= radius ** 2) & ~union


def prepare_full_resolution_masks(results):
    """Cache original mask pixels so full resolution plots also work offline."""
    if 'full_resolution_masks' in results or 'mask_background' not in results:
        return False
    paths = results.get('mask_paths', [])
    if len(paths) != len(results['roi_labels']) or not paths:
        return False
    masks = []
    for path in paths:
        try:
            with Image.open(path) as image:
                masks.append(np.any(np.asarray(image.convert('RGB')) > 0, axis=-1))
        except FileNotFoundError:
            print('Full resolution overlay unavailable: original masks are not cached or accessible.')
            return False
    results['full_resolution_masks'] = masks
    return True


def roi_plot_colors(results):
    """Keep anatomical colors stable when ROI order changes."""
    colors = []
    for r, label in enumerate(results['roi_labels']):
        label = label.lower()
        colors.append('#FFFF00' if 'choroid' in label else
                      '#FF0000' if 'arter' in label else
                      '#0000FF' if 'vein' in label else
                      results['roi_colors'][r])
    return colors


def eyeflow_colormap(kind, color=None):
    """256 Lab-interpolated colors matching EyeFlow's cmapLAB.

    Reference: https://github.com/DigitalHolography/EyeFlowMatlab/blob/main/Tools/CacheClass.m
    and Segmentation/createMasks.m (neighbors); yellow choroid is our extension.
    """
    import cv2

    anchors = {
        'artery': [(0, 0, 0), (1, 0, 0), (1, 1, 0), (1, 1, 1)],
        'vein': [(0, 0, 0), (0, 0, 1), (0, 1, 1), (1, 1, 1)],
        'overlap': [(0, 0, 0), (.5, 0, .5), (1, 0, 1), (1, 1, 1)],
        'neighbors': [(0, 1, 0), (1, 1, 1)],
        'choroid': [(0, 0, 0), (1, 1, 0), (1, 1, 1)],
    }.get(kind)
    if anchors is None:
        anchors = [(0, 0, 0), color, (1, 1, 1)]
    rgb = np.asarray(anchors, dtype=np.float32)
    lab = cv2.cvtColor(rgb[None], cv2.COLOR_RGB2LAB)[0]
    # MATLAB's cmapLAB rounds segment boundaries and includes both endpoints
    # in each segment, rather than interpolating one continuous global axis.
    boundaries = np.floor(np.linspace(0, 256, len(anchors)) + .5).astype(int)
    ramp = np.concatenate([np.linspace(lab[i], lab[i + 1], stop - start)
                           for i, (start, stop) in enumerate(zip(boundaries[:-1], boundaries[1:]))])
    return np.clip(cv2.cvtColor(ramp.astype(np.float32)[None], cv2.COLOR_LAB2RGB)[0], 0, 1)


def mask_overlay_image(results, neighbors=False, full_resolution=False):
    """Apply EyeFlow's Neighbors colormaps to the normalized moment0ff image."""
    from matplotlib.colors import to_rgb

    background = results['mask_background']
    source_masks = results['full_resolution_masks'] if full_resolution else results['masks']
    if full_resolution:
        # Never shrink original masks to the spectrogram or background grid.
        height = max(background.shape[0], *(mask.shape[0] for mask in source_masks))
        width = max(background.shape[1], *(mask.shape[1] for mask in source_masks))
        background = np.asarray(Image.fromarray(background).resize(
            (width, height), Image.Resampling.BILINEAR))
    valid = background[np.isfinite(background)]
    low, high = (valid.min(), valid.max()) if valid.size else (0, 1)
    gray = np.clip((np.nan_to_num(background, nan=low) - low) / max(high - low, 1e-12), 0, 1)
    indices = np.floor(gray * 255 + .5).astype(int)
    rgb = np.repeat(gray[..., None], 3, axis=-1)
    # Standard overlays use the estimator grid; the additional combined overlay
    # keeps the original mask boundaries and scales the support radius physically.
    masks = np.asarray([np.asarray(Image.fromarray(mask).resize(
        (background.shape[1], background.shape[0]), Image.Resampling.NEAREST), dtype=bool)
        for mask in source_masks])
    colors = np.asarray([to_rgb(c) for c in roi_plot_colors(results)])
    coverage = masks.sum(axis=0)
    mixed = np.zeros_like(rgb)
    arteries = np.zeros(background.shape, bool)
    veins = np.zeros(background.shape, bool)
    for mask, label, color in zip(masks, results['roi_labels'], colors):
        label = label.lower()
        kind = ('choroid' if 'choroid' in label else 'artery' if 'arter' in label else
                'vein' if 'vein' in label else 'custom')
        mixed[mask] += eyeflow_colormap(kind, color)[indices[mask]]
        if kind == 'artery':
            arteries |= mask
        elif kind == 'vein':
            veins |= mask
    mixed /= np.maximum(coverage[..., None], 1)
    inside = coverage > 0
    rgb[inside] = mixed[inside]
    overlap = arteries & veins
    rgb[overlap] = eyeflow_colormap('overlap')[indices[overlap]]
    if neighbors:
        if full_resolution:
            from scipy.ndimage import distance_transform_edt

            # Smooth native-mask boundaries with the same radius in estimator
            # pixels, allowing different horizontal and vertical scale factors.
            sampling = np.asarray(results['masks'].shape[-2:]) / np.asarray(background.shape)
            radius = min(100, max(1, int(round(results['inpaint_radius']))))
            band = (distance_transform_edt(~inside, sampling=sampling) <= radius) & ~inside
        else:
            band = inpainting_neighborhood(results.get('inpainting_masks', results['masks']),
                                           results['inpaint_radius'])
            # Show only this mask's part of the shared support band, excluding
            # every other vessel mask from the background neighborhood.
            band &= inpainting_neighborhood(results['masks'], results['inpaint_radius'])
            band = np.asarray(Image.fromarray(band).resize(
                (background.shape[1], background.shape[0]), Image.Resampling.NEAREST), dtype=bool)
        rgb[band] = eyeflow_colormap('neighbors')[indices[band]]
    return rgb


def plot_mask_overlays(results, include_full_resolution=False):
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    if 'mask_background' not in results:
        return {}
    figures = {}
    variants = [(False, False), (True, False)]
    if include_full_resolution and 'full_resolution_masks' in results:
        variants.append((True, True))
    for neighbors, full_resolution in variants:
        figure, ax = plt.subplots(layout='constrained')
        ax.imshow(mask_overlay_image(results, neighbors, full_resolution), origin='upper', interpolation='nearest')
        ax.set_axis_off()
        if not full_resolution:
            entries = [Patch(facecolor=color, label=label.replace('_', ' '))
                       for label, color in zip(results['roi_labels'], roi_plot_colors(results))]
            if neighbors:
                entries.append(Patch(facecolor=NEIGHBOR_COLOR, label='Inpainting neighborhood'))
            ax.legend(handles=entries, loc='upper left', bbox_to_anchor=(1.01, 1), frameon=False)
            ax.set_title('Time-averaged moment0ff' + (' with inpainting neighborhood' if neighbors else ' with masks'))
        figures['moment0ff_masks' + ('_inpainting' if neighbors else '') +
                ('_full_resolution' if full_resolution else '')] = figure
    return figures


def plot_results(results):
    """Separate exports per mask; combined overlays live in the all_masks folder."""
    configure_plot_style()
    colors = roi_plot_colors(results)
    figures = {}
    folders = [mask_folder(label) for label in results['roi_labels']]
    if len(set(folders)) != len(folders) or 'all_masks' in folders:
        raise ValueError('Mask labels must produce distinct folder names other than all_masks.')
    for r, folder in enumerate(folders):
        selected = dict(results, roi_labels=[results['roi_labels'][r]],
                        roi_colors=[colors[r]],
                        masks=results['masks'][r:r + 1], inpainting_masks=results['masks'])
        selected['traces'] = {name: values[:, r:r + 1] for name, values in results['traces'].items()}
        selected['sweeps'] = {name: dict(sweep, values=sweep['values'][:, r:r + 1])
                              for name, sweep in results.get('sweeps', {}).items()}
        if 'phase' in results:
            selected['phase'] = dict(results['phase'])
            if 'mean_spectra' in results['phase']:
                selected['phase']['mean_spectra'] = {
                    name: values[r:r + 1] for name, values in results['phase']['mean_spectra'].items()}
        single = plot_single_mask(selected)
        single.update(plot_mask_overlays(selected))
        figures.update({f'{name}/{folder}': figure for name, figure in single.items()})
    combined = dict(results, roi_colors=colors)
    figures.update({f'{name}/all_masks': figure for name, figure in
                    plot_mask_overlays(combined, include_full_resolution=True).items()})
    for figure in figures.values():
        figure.set_size_inches(FIGURE_WIDTH_INCHES, FIGURE_WIDTH_INCHES / GOLDEN_RATIO)
    return figures


def plot_single_mask(results):
    import matplotlib.pyplot as plt
    from matplotlib.colors import to_rgb

    figures = {}
    bands = results['bands']
    scale = velocity_scale(results)
    definitions = (
        ('moment_0', 'moment_0_mean_map', 'roi_moment_0_traces', 'Moment 0', 'Saved power units'),
        ('sigma_proxy', None, 'roi_sigma_proxy_traces', 'Spectral broadening', 'Spectral broadening (Hz)'),
        ('sigma_background', 'sigma_background_mean_map', 'roi_sigma_background_traces', 'Background broadening', 'Spectral broadening (Hz)'),
        ('velocity_proxy', 'velocity_proxy_mean_map', 'roi_velocity_proxy_traces', 'Velocity proxy', 'velocity proxy (mm/s)'),
    )
    columns = min(2, len(bands))
    rows = int(np.ceil(len(bands) / columns))
    for name, map_name, trace_name, title, ylabel in definitions:
        factor = scale if name == 'velocity_proxy' else 1
        for kind, filename in (('map', map_name), ('trace', trace_name)):
            if filename is None:
                continue
            figure, axes = plt.subplots(rows, columns, squeeze=False, layout='constrained')
            for b, (low, high) in enumerate(bands):
                ax = axes.flat[b]
                ax.set_title(f'{low:g} <= |f| < {high:g} Hz')
                if kind == 'map':
                    image = results['mean_maps'][name][b] * factor
                    options = dict(cmap='gray' if name == 'moment_0' else 'cividis')
                    if name == 'velocity_proxy':
                        finite = image[np.isfinite(image)]
                        limit = max(np.max(np.abs(finite)), 1e-12) if finite.size else 1
                        options = dict(cmap='PuOr', vmin=-limit, vmax=limit)
                    artist = ax.imshow(image, origin='upper', interpolation='nearest', **options)
                    figure.colorbar(artist, ax=ax, label=ylabel)
                    if results['masks'][0].any() and not results['masks'][0].all():
                        ax.contour(results['masks'][0], levels=[.5], colors=results['roi_colors'], linewidths=.7)
                    ax.set_axis_off()
                else:
                    ax.plot(results['time'], results['traces'][name][b, 0] * factor,
                            color=results['roi_colors'][0])
                    ax.set(xlabel='time (s)', ylabel=ylabel)
                    ax.grid(True)
            for ax in list(axes.flat)[len(bands):]:
                ax.set_visible(False)
            figure.suptitle(f"{results['roi_labels'][0].replace('_', ' ')}: {title}")
            figures[filename] = figure
    figure, ax = plt.subplots(layout='constrained')
    image = np.zeros((*results['masks'][0].shape, 3))
    image[results['masks'][0]] = to_rgb(results['roi_colors'][0])
    ax.imshow(image, origin='upper', interpolation='nearest')
    ax.set_axis_off()
    ax.set_title(results['roi_labels'][0].replace('_', ' '))
    figures['roi_masks'] = figure
    figures.update(plot_sweeps(results))
    figures.update(plot_phases(results))
    return figures


def plot_sweeps(results):
    import matplotlib.pyplot as plt
    from matplotlib.colors import Normalize
    from matplotlib.cm import ScalarMappable

    figures = {}
    if 'sweeps' not in results:
        print('Sweep results are absent; run with PLOT_ONLY = False to generate them.')
    for name, sweep in results.get('sweeps', {}).items():
        bands = sweep['bands']
        varying = bands[:, 1 if name == 'upper' else 0] / 1000
        norm = Normalize(vmin=varying.min(), vmax=varying.max())
        cmap = plt.get_cmap('cividis')
        figure, axes = plt.subplots(1, len(results['roi_labels']), squeeze=False,
            sharex=True, sharey=True, figsize=(5 * len(results['roi_labels']), 4), layout='constrained')
        for r, (ax, label) in enumerate(zip(axes[0], results['roi_labels'])):
            for b, frequency in enumerate(varying):
                ax.plot(results['time'], sweep['values'][b, r] * velocity_scale(results), color=cmap(norm(frequency)))
            ax.set(title=label.replace('_', ' '), xlabel='time (s)', ylabel='velocity proxy (mm/s)')
            ax.grid(True)
        fixed = bands[0, 0 if name == 'upper' else 1] / 1000
        fixed_name, varying_name = ('f1', 'f2') if name == 'upper' else ('f2', 'f1')
        figure.suptitle(f'Velocity proxy: fixed {fixed_name} = {fixed:g} kHz')
        figure.colorbar(ScalarMappable(norm=norm, cmap=cmap), ax=list(axes[0]),
                        label=f'{varying_name} (kHz)', ticks=varying if len(varying) <= 8 else None)
        figures[f'roi_velocity_proxy_{name}_frequency_sweep'] = figure
    return figures


def plot_phases(results):
    import matplotlib.pyplot as plt

    if 'phase' not in results:
        print('Phase results are absent; run with PLOT_ONLY = False to generate them.')
        return {}
    phase = results['phase']
    time = results['time']
    scale = velocity_scale(results)
    figure, axes = plt.subplots(2, 1, sharex=True, figsize=(12, 6), layout='constrained')
    axes[0].plot(time, phase['raw'] * scale, color='silver')
    axes[0].plot(time, phase['smoothed'] * scale, color='#0072B2')
    axes[1].plot(time, phase['derivative'] * scale, color='black')
    threshold = phase['settings'].get('min_derivative_hz_per_second')
    if threshold is not None:
        axes[1].axhline(threshold * scale, color='#D55E00', linestyle='--')
    peaks = phase['peak_indices']
    for ax, values in zip(axes, (phase['smoothed'] * scale, phase['derivative'] * scale)):
        ax.plot(time[peaks], values[peaks], 'o', color='#D55E00', markersize=4)
        for name, color in (('systole', '#F6E5CB'), ('diastole', '#DDECF4')):
            mask = phase[f'{name}_mask']
            edges = np.diff(np.r_[False, mask, False].astype(int))
            for start, stop in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
                right = time[stop] if stop < len(time) else time[-1]
                ax.axvspan(time[start], right, color=color, zorder=-1)
        ax.grid(True)
    axes[0].set(title=f"{phase['settings']['roi'].replace('_', ' ')}: raw, smoothed, upstrokes",
                ylabel='velocity proxy (mm/s)')
    derivative_title = 'Time derivative; systole shaded amber, diastole shaded blue'
    if threshold is not None:
        derivative_title += f'; threshold {threshold * scale:g} mm/s$^2$ (dashed)'
    axes[1].set(title=derivative_title,
                ylabel=r'Derivative (mm/s$^2$)', xlabel='time (s)')
    low, high = phase['reference_band']
    figure.suptitle(f'Upstroke detection: {low:g} <= |f| < {high:g} Hz; {phase["status"]}')
    figures = {'systole_detection_debug': figure}
    if 'mean_spectra' not in phase:
        return figures
    figure, axes = plt.subplots(1, 2, sharex=True, sharey=True, layout='constrained')
    for ax, name in zip(axes, ('systole', 'diastole')):
        for r, label in enumerate(results['roi_labels']):
            ax.plot(phase['frequencies_hz'], phase['mean_spectra'][name][r],
                    color=results['roi_colors'][r], label=label.replace('_', ' '))
        ax.set(title=name.capitalize(), xlabel='|f| (Hz)', ylabel='Saved power units', yscale='log')
        ax.grid(True)
        ax.legend()
    figure.suptitle('Phase-averaged ROI spectra')
    figures['roi_systole_diastole_spectra'] = figure
    return figures


def save_figure_exports(output, name, figure):
    """Write the native overlay as pixels only; other plots keep their formats."""
    directory = Path(output) / name
    directory.mkdir(parents=True, exist_ok=True)
    stem = Path(name).parts[0]
    if stem == 'moment0ff_masks_inpainting_full_resolution':
        image = np.asarray(figure.axes[0].images[0].get_array())
        path = directory / f'{stem}.png'
        Image.fromarray(np.rint(np.clip(image, 0, 1) * 255).astype(np.uint8)).save(path)
        (directory / f'{stem}.eps').unlink(missing_ok=True)
        print(f'Saved {path}')
        return
    for extension in FIGURE_FORMATS:
        path = directory / f'{stem}.{extension}'
        figure.savefig(path, dpi=FIGURE_DPI)
        print(f'Saved {path}')


def main(*, plots_only=False):
    import matplotlib
    if not SHOW_FIGURES:
        matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    output = Path(OUTPUT_DIR)
    snapshot = output / RESULTS_FILENAME
    if not (PLOT_ONLY or plots_only):
        results = prepare_estimators(snapshot)
        prepare_phases(results)
        save_results(snapshot, results)
        print(f'Saved {snapshot}')
    results = load_results(snapshot)
    if prepare_full_resolution_masks(results):
        save_results(snapshot, results)
    figures = plot_results(results)
    try:
        for name, figure in figures.items():
            save_figure_exports(output, name, figure)
        # Remove known superseded flat exports and stale optional figures only.
        names = {Path(key).parts[0] for key in figures} | {
            'band_power_mean_map', 'roi_band_power_traces',
            'systole_moment_0_mean_map', 'diastole_moment_0_mean_map',
            'roi_systole_diastole_spectra', 'moment0ff_masks', 'moment0ff_masks_inpainting',
            'moment0ff_masks_inpainting_full_resolution'}
        for name in names:
            for extension in ('png', 'eps'):
                (output / f'{name}.{extension}').unlink(missing_ok=True)
                for stale in (output / name).glob(f'*/{name}.{extension}'):
                    key = f'{name}/{stale.parent.name}'
                    if key not in figures:
                        stale.unlink()
        if SHOW_FIGURES:
            plt.show()
    finally:
        for figure in figures.values():
            plt.close(figure)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plots_only', action='store_true',
                        help='Regenerate cached figures; original masks are needed once for full resolution overlays.')
    main(plots_only=parser.parse_args().plots_only)
