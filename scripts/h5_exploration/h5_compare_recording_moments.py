"""Save and display raw band moments, ROI time traces, and ROI spectra.

Edit the startup lists below, or run, for example::

    python scripts/h5_exploration/h5_compare_recording_moments.py a.cine b.holo \
        --mask artery.png --mask background.png --band 1000 5000 --band 5000 10000

All plots are saved by default. Use --plots followed
by plot names to select individual estimators/variants, or --all-plots for all.
All estimators and Telea backgrounds are computed and saved to res.h5 in the
output directory before plotting. Use --plot_only to regenerate figures solely
from this file, without reading recordings/masks or recomputing results.
For example: python scripts/h5_exploration/h5_compare_recording_moments.py --plot_only
Use --output-dir to select a different results directory. Plot-only uses the
saved bands, ROIs, and image moment mode; --plots and --scale still apply.
Figures are always saved; --show enables interactive display (off by default).
Use --no-progress to hide computation/cache progress bars.
Use --moment moment1_absolutehz for absolute-frequency weighting, --scale linear
for linear spectra. Bands are in Hz. Output
defaults to outputs/spectrogram moments figures under the current working
directory. Any nonzero PNG pixel selects ROI.
The roi_regions grid shows acquisitions in rows and ROI labels in columns.
All figures are saved as PNG and EPS before display. Needed H5 datasets are
cached as uncompressed NPY files under the local temporary directory
(holodoppler/recording_moments) and memory-mapped on reruns.
Use --cache-dir to override this folder, or --no-cache to read the source H5.
Cached arrays are reused regardless of source timestamps or plot selections.
Only missing datasets are copied; --refetch explicitly refreshes cached data.
Bands exceeding an acquisition's effective Nyquist frequency are not cached
or computed, and their grid panels are left blank.
Stored spectra are assumed to be in unshifted FFT order (frequency, y, x).
Band images use low <= |f| < high bounds, matching the default pipeline.
Missing moment ranges can be formed by summing adjacent stored ranges before
calculating estimators/inpainting. Excluded internal boundary bins remain absent.

For masks adjusted separately for each recording, repeat --mask-set in the
same order as the recording inputs, for example (one command line)::

    python scripts/h5_exploration/h5_compare_recording_moments.py a.cine b.holo
        --mask-set a_retinal_arteries.png a_retinal_veins.png
        --mask-set b_retinal_veins.png b_retinal_arteries.png --band 1000 5000

Mask order within each set does not matter: filename tags identify the ROI.
Default tags are retinal_arteries, retinal_veins, and choroidal_arteries.
Use repeated --roi-tag options for custom tags. Missing ROIs are marked as
unavailable; duplicate or ambiguous tag matches are rejected.

Saved moment1 band traces are plotted when available. Estimator signals use
pixelwise f_avg=m1/m0, f_rms=sqrt(m2/m0), sigma_proxy=sqrt(m2/mean_xy(m0)),
and mu_proxy=m1/mean_xy(m0), followed by an ROI mean. The full-image m0 mean
is recalculated each frame. Additional figures subtract a Telea-inpainted
background under the union of that recording's masks (--inpaint-radius, pixels).
The inpainted background itself is also averaged within each ROI and plotted
as roi_<estimator>_inpainted_background PNG/EPS figures.
Moment0 also has inpainted-background and background-subtracted ROI traces,
calculated directly from each saved moment0 frame, without normalization.
v_proxy uses sign(sigma_proxy - background) * sqrt(abs(sigma_proxy**2 -
background**2)), calculated pixelwise before the ROI mean; select --plots v_proxy.
Use --plots sigma_proxy_inpainted_background_image (or another estimator name)
to export the temporal mean of the full inpainted images. Finite frames are
averaged per pixel; pixels without valid frames remain NaN.
Invalid pixels are omitted from ROI means; unavailable data are annotated.

Required processing YAML (merge into the existing outputs mapping)::

    moments_frequency_ranges: [[1000, 6000], [6000, 18500], [18500, 37000], [37000, 51000]]
    outputs:
      averaged_spectrogram: [h5]
      moment0: [h5]
      "moment[012]_range_*": [h5]
      "moment*_time_projection": []  # Optional: these are not needed by this script.

Previously processed files without moment2 ranges still provide m1-based
estimators; reprocessing with moment2 exports enables f_rms and sigma_proxy.
"""

import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import h5py
import numpy as np
from PIL import Image
from tqdm.auto import tqdm

try:
    from scripts.h5_exploration.h5_spectra_normalization import effective_sampling_frequency
except ModuleNotFoundError:
    from h5_spectra_normalization import effective_sampling_frequency


FILEPATHS = [
    # r"Z:\261119_111kHz\261012_AUZ_37kHz_2.cine",
    # r"Z:\261119_111kHz\261012_AUZ_74kHz_2.cine",
    r"Z:\261119_111kHz\261012_AUZ_111kHz_2.cine"
]
MASK_PATHS = []
# Optional mapping from recording path to its own list of PNG masks. When used,
# supply an entry for every recording in FILEPATHS. Example:
MASK_PATHS_BY_RECORDING = {
    # r"Z:\261119_111kHz\261012_AUZ_37kHz_2.cine" : [
    #     r"C:\Users\Ivashka\Pictures\sampling_rate\masks\37_retinal_veins.png",
    #     r"C:\Users\Ivashka\Pictures\sampling_rate\masks\37_retinal_arteries.png",
    #     r"C:\Users\Ivashka\Pictures\sampling_rate\masks\37_choroidal_arteries.png",
    # ],
    # r"Z:\261119_111kHz\261012_AUZ_74kHz_2.cine" : [
    #     r"C:\Users\Ivashka\Pictures\sampling_rate\masks\74_retinal_veins.png",
    #     r"C:\Users\Ivashka\Pictures\sampling_rate\masks\74_retinal_arteries.png",
    #     r"C:\Users\Ivashka\Pictures\sampling_rate\masks\74_choroidal_arteries.png",

    # ],
    r"Z:\261119_111kHz\261012_AUZ_111kHz_2.cine" : [
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\111_choroidal_arteries.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\111_retinal_arteries.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\111_retinal_veins.png"
    ]
}
ROI_TAGS = ['retinal_arteries', 'retinal_veins', 'choroidal_arteries']
FREQUENCY_BANDS_HZ = [[1000, 3000], [3000, 6000], [6000, 18300], [18300, 51000], [58000, 75000]]
MOMENT_MODE = 'moment0'
SPECTRUM_SCALE = 'loglog'
INPAINT_RADIUS = 3.0
CACHE_DIR = Path(tempfile.gettempdir()) / 'holodoppler' / 'recording_moments'
MODES = ('moment0', 'moment1', 'moment2', 'moment1_absolutehz')
ESTIMATOR_REQUIREMENTS = {
    'f_avg': (0, 1), 'f_rms': (0, 2),
    'sigma_proxy': (0, 2), 'mu_proxy': (0, 1),
}
SIGNAL_REQUIREMENTS = {'moment0': (0,), **ESTIMATOR_REQUIREMENTS}
ROI_COLORS = {'retinal_arteries': 'darkred', 'choroidal_arteries': 'red',
              'retinal_veins': 'darkblue'}
PLOT_SIGNALS = {
    'v_proxy': ('sigma_proxy', 'quadratic_corrected'),
    'moment0': ('moment0', 'raw'), 'moment1': ('moment1', 'raw'),
    **{name: (name, 'raw') for name in ESTIMATOR_REQUIREMENTS},
    **{f'{name}_{suffix}': (name, variant)
       for name in SIGNAL_REQUIREMENTS
       for suffix, variant in [('minus_inpainted', 'corrected'),
                               ('inpainted_background_image', 'background_image'),
                               ('inpainted_background', 'background')]},
}
PLOT_CHOICES = ('images', 'spectra', 'regions', *PLOT_SIGNALS)
DEFAULT_PLOTS = ('moment0', 'f_rms', 'moment0_minus_inpainted', 'spectra')


def selected_plots(plots):
    selected = set(PLOT_CHOICES if plots is None else plots)
    if not selected or selected - set(PLOT_CHOICES):
        raise ValueError(f'Choose plots from {PLOT_CHOICES}.')
    return selected


def roi_color(label, index):
    """Use anatomical colors for tags and legacy filenames; cycle custom ROIs."""
    import matplotlib.pyplot as plt

    stem = Path(label).stem.casefold()
    for tag, color in ROI_COLORS.items():
        if tag in stem:
            return color
    return plt.get_cmap('tab20')(index % 20)


def prepare_mask_sets(filepaths, shared_masks, mask_sets=None, tags=ROI_TAGS):
    """Return recording-specific paths aligned by case-insensitive ROI tags.

Shared masks retain the original behavior and use their full stems as labels.
Per-recording sets may omit a tag, but every provided mask must match one tag.
"""
    if mask_sets is None:
        if not shared_masks:
            raise ValueError('Supply --mask or one --mask-set per recording.')
        return [list(shared_masks) for _ in filepaths], [Path(p).stem for p in shared_masks]
    if len(mask_sets) != len(filepaths):
        raise ValueError('Supply exactly one --mask-set per recording, in input order.')
    if not tags or any(not tag.strip() for tag in tags) or len({t.casefold() for t in tags}) != len(tags):
        raise ValueError('ROI tags must be nonempty and unique (case-insensitive).')
    mappings = []
    for recording, paths in zip(filepaths, mask_sets):
        mapping = {}
        for path in paths:
            matches = [tag for tag in tags if tag.casefold() in Path(path).stem.casefold()]
            if len(matches) != 1:
                raise ValueError(f'{recording}: mask {path} must match exactly one ROI tag; '
                                 f'matched {matches}. Use --roi-tag to configure tags.')
            tag = matches[0]
            if tag in mapping:
                raise ValueError(f'{recording}: duplicate masks for ROI tag {tag}.')
            mapping[tag] = path
        mappings.append(mapping)
    labels = [tag for tag in tags if any(tag in mapping for mapping in mappings)]
    if not labels:
        raise ValueError('No tagged ROI masks were supplied.')
    return [[mapping.get(tag) for tag in labels] for mapping in mappings], labels


def resolve_h5(filepath):
    source = Path(filepath).expanduser()
    if source.is_file() and source.suffix.lower() in ('.h5', '.hdf5'):
        return source
    if source.suffix.lower() not in ('.cine', '.holo'):
        raise ValueError(f'Expected a .cine, .holo, or H5 path: {source}')
    folder = source.parent / source.stem / f'{source.stem}_HD' / 'h5'
    if not folder.is_dir():
        raise FileNotFoundError(f'H5 folder not found: {folder}')
    files = sorted(p for p in folder.iterdir()
                   if p.is_file() and p.suffix.lower() in ('.h5', '.hdf5'))
    if len(files) != 1:
        raise ValueError(f'Expected exactly one H5 file in {folder}; found {len(files)}. '
                         'Supply a direct H5 path to disambiguate.')
    return files[0]


def validate_bands(bands):
    if not bands:
        raise ValueError('Choose at least one frequency band with --band LOW HIGH.')
    for low, high in bands:
        if not np.isfinite([low, high]).all() or not 0 <= low < high:
            raise ValueError('Bands must satisfy finite 0 <= LOW < HIGH, in Hz.')


def load_mask(path, shape):
    with Image.open(path) as image:
        if image.format != 'PNG':
            raise ValueError(f'Mask must be PNG: {path}')
        if image.size != (shape[1], shape[0]):
            raise ValueError(f'Mask {path} size {image.size} does not match '
                             f'image size {(shape[1], shape[0])}.')
        rgba = np.asarray(image.convert('RGBA'))
        rgb = rgba[..., :3]
        mask = np.any(rgb > 0, axis=-1)
        if not mask.any():
            raise ValueError(f'Mask ROI is empty: {path}')
        return mask


def matching_moment(handle, parameters, band, order=0):
    """Match numeric bounds, never assume that the range index is zero."""
    low, high = band
    base = f'moment{order}'
    for name in sorted(handle):
        match = re.fullmatch(rf'{base}_range_\d+_([^_]+)_([^_]+)', name)
        if match:
            try:
                bounds = tuple(map(float, match.groups()))
            except ValueError:
                continue
            if bounds == (low, high):
                return name
    if base in handle:
        try:
            bounds = (float(parameters['low_freq']), float(parameters['high_freq']))
        except (KeyError, TypeError, ValueError):
            return None
        if bounds == (low, high):
            return base
    return None


def band_within_nyquist(band, fs):
    low, high = band
    return 0 <= low < high <= fs / 2


def matching_moment_parts(handle, parameters, band, order=0):
    """Prefer an exact moment, otherwise sum a chain of adjacent stored ranges.

    Strict-bound component ranges retain their excluded internal boundary bins.
    """
    exact = matching_moment(handle, parameters, band, order)
    if exact is not None:
        return (exact,)
    candidates = {}
    for name in sorted(handle):
        match = re.fullmatch(rf'moment{order}_range_\d+_([^_]+)_([^_]+)', name)
        if match:
            try:
                low, high = map(float, match.groups())
            except ValueError:
                continue
            if band[0] <= low < high <= band[1]:
                candidates.setdefault(low, []).append((high, name))
    paths = {band[1]: ()}
    for low in sorted(candidates, reverse=True):
        for high, name in sorted(candidates[low], reverse=True):
            if high in paths:
                paths[low] = (name, *paths[high])
                break
    return paths.get(band[0], ())


def moment_within_nyquist(name, parameters):
    """Filter both range-qualified moment names and the unqualified fallback."""
    match = re.fullmatch(r'moment[012]_range_\d+_([^_]+)_([^_]+)', name)
    try:
        if match:
            band = tuple(map(float, match.groups()))
        elif re.fullmatch(r'moment[012]', name):
            band = (float(parameters['low_freq']), float(parameters['high_freq']))
        else:
            return True
        fs, _ = effective_sampling_frequency(parameters)
        return band_within_nyquist(band, fs)
    except (KeyError, TypeError, ValueError):
        return False


def cache_datasets(path, bands, cache_dir=CACHE_DIR, orders=(0, 1, 2),
                   need_spectrum=True, progress=True, refetch=False):
    """Keep one persistent cache per source; only explicit refetch replaces data."""
    if cache_dir is None:
        return path
    path = Path(path).resolve()
    cache_dir = Path(cache_dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)
    identity = os.path.normcase(str(path))
    cached = cache_dir / hashlib.sha256(('persistent-npy:' + identity).encode()).hexdigest()
    cached.mkdir(parents=True, exist_ok=True)
    manifest_path = cached / 'manifest.json'
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    else:
        manifest = dict(source=str(path), datasets={}, checked=[])
        # Reuse arrays from the previous selection/timestamp-keyed caches locally.
        # Hard links avoid copying large arrays or reading the source H5 again.
        candidates = sorted(cache_dir.glob('*/manifest.json'),
                            key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for candidate in candidates:
            if candidate == manifest_path:
                continue
            try:
                previous = json.loads(candidate.read_text(encoding='utf-8'))
                if os.path.normcase(previous.get('source', '')) != identity:
                    continue
                previous_parameters = json.loads(np.load(
                    candidate.parent / 'HD_parameters.npy', allow_pickle=False)[()])
                for name, metadata in previous['datasets'].items():
                    if not moment_within_nyquist(name, previous_parameters):
                        continue
                    existing = candidate.parent / f'{name}.npy'
                    destination = cached / f'{name}.npy'
                    if name not in manifest['datasets'] and existing.is_file():
                        if not destination.exists():
                            try:
                                os.link(existing, destination)
                            except OSError:
                                import shutil
                                shutil.copyfile(existing, destination)
                        manifest['datasets'][name] = metadata
                if 'source_signature' in previous:
                    signature = json.loads(previous['source_signature'])
                    selection = json.loads(signature[1])
                    for band in selection[1]:
                        for order in selection[2]:
                            manifest['checked'].append([order, *map(float, band)])
            except (OSError, KeyError, ValueError, TypeError, IndexError):
                continue

    metadata = dict(manifest['datasets'])
    checked = {tuple(item) for item in manifest.get('checked', [])}
    requested = {(order, float(low), float(high)) for low, high in bands for order in orders}
    available = {name: info for name, info in metadata.items()
                 if (cached / f'{name}.npy').is_file()}
    parameters = None
    if 'HD_parameters' in available and not refetch:
        parameters = json.loads(np.load(cached / 'HD_parameters.npy', allow_pickle=False)[()])
    unresolved = set()
    required = {'HD_parameters'}
    if need_spectrum:
        required.add('averaged_spectrogram')
    elif 'averaged_spectrogram' not in available:
        required.add('spectrum_shape')
    for order, low, high in requested:
        if parameters is not None and not band_within_nyquist(
                (low, high), effective_sampling_frequency(parameters)[0]):
            continue
        parts = matching_moment_parts(metadata, parameters or {}, (low, high), order)
        if parts:
            required.update(parts)
        elif (order, low, high) not in checked:
            unresolved.add((order, low, high))
    missing = required - set(available)
    if not refetch and not unresolved and not missing:
        if not manifest_path.exists():
            manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        print(f'Using NPY cache {cached}', flush=True)
        return cached

    with tempfile.TemporaryDirectory(dir=cache_dir) as temporary_dir:
        temporary = Path(temporary_dir)
        with h5py.File(path, 'r') as source:
            if parameters is None or refetch:
                parameters = json.loads(source['HD_parameters'][()])
            if refetch:
                # Refresh previously cached arrays as well, so switching plots later
                # cannot silently mix old and explicitly refreshed data.
                names = {name for name in metadata if (name in source or name == 'spectrum_shape')
                         and moment_within_nyquist(name, parameters)}
                metadata = {}
                checked = set()
                to_resolve = requested
            else:
                names = set(missing)
                to_resolve = unresolved
            for order, low, high in to_resolve:
                if not band_within_nyquist((low, high), effective_sampling_frequency(parameters)[0]):
                    continue
                parts = matching_moment_parts(source, parameters, (low, high), order)
                names.update(parts)
                checked.add((order, low, high))
            if refetch:
                names.update(required & {'HD_parameters', 'averaged_spectrogram', 'spectrum_shape'})
            if not refetch:
                names -= set(available)
            if names:
                print(f"{'Refetching' if refetch else 'Caching missing'} NPY datasets: "
                      + ', '.join(sorted(names)), flush=True)
            for name in sorted(names):
                destination = temporary / f'{name}.npy'
                if name in ('HD_parameters', 'spectrum_shape'):
                    array = (np.asarray(json.dumps(parameters)) if name == 'HD_parameters' else
                             np.asarray(source['averaged_spectrogram'].shape, dtype=np.int64))
                    np.save(destination, array, allow_pickle=False)
                    metadata[name] = dict(shape=list(array.shape), dtype=array.dtype.str)
                    continue
                data = source[name]
                target = np.lib.format.open_memmap(destination, mode='w+',
                                                   dtype=data.dtype, shape=data.shape)
                try:
                    if data.ndim == 0:
                        target[()] = data[()]
                    elif data.shape[0]:
                        plane_bytes = max(1, int(np.prod(data.shape[1:])) * data.dtype.itemsize)
                        step = max(1, (16 * 1024**2) // plane_bytes)
                        for start in tqdm(range(0, data.shape[0], step),
                                          desc=f'Cache {name}', unit='chunk', disable=not progress):
                            target[start:start + step] = data[start:start + step]
                    target.flush()
                finally:
                    target._mmap.close()
                metadata[name] = dict(shape=list(data.shape), dtype=data.dtype.str)
        manifest = dict(source=str(path), datasets=metadata, checked=sorted(checked))
        (temporary / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        for name in names:
            os.replace(temporary / f'{name}.npy', cached / f'{name}.npy')
        os.replace(temporary / 'manifest.json', manifest_path)
    return cached


class NpyDatasets(dict):
    """Dataset mapping carrying the source filename for validation messages."""


@contextmanager
def open_npy_datasets(folder, manifest):
    with ExitStack() as stack:
        datasets = NpyDatasets()
        datasets.filename = manifest['source']
        for name in manifest['datasets']:
            array = np.load(folder / f'{name}.npy', mmap_mode='r', allow_pickle=False)
            if isinstance(array, np.memmap):
                stack.callback(array._mmap.close)
            datasets[name] = array
        yield datasets


@contextmanager
def open_recording_datasets(path, bands, cache_dir, **cache_options):
    cached = cache_datasets(path, bands, cache_dir, **cache_options)
    if cache_dir is None:
        with h5py.File(path, 'r') as handle:
            yield handle
    else:
        manifest = json.loads((cached / 'manifest.json').read_text(encoding='utf-8'))
        with open_npy_datasets(cached, manifest) as datasets:
            yield datasets


def roi_means(image, masks):
    """Finite-pixel means; empty or missing ROIs produce NaN without warnings."""
    values = np.full(len(masks), np.nan)
    for r, mask in enumerate(masks):
        if mask is not None:
            selected = image[mask]
            selected = selected[np.isfinite(selected)]
            if selected.size:
                values[r] = selected.mean(dtype=np.float64)
    return values


def estimator_maps(moments, estimators=None):
    """Calculate pixelwise estimators before any ROI averaging, in Hz."""
    if 0 not in moments:
        return {}
    m0 = moments[0]
    # A nonfinite full-image input makes the full-image normalization unavailable.
    mean_m0 = m0.mean(dtype=np.float64) if np.isfinite(m0).all() else np.nan
    maps = {}
    for name, requirements in ESTIMATOR_REQUIREMENTS.items():
        if estimators is not None and name not in estimators:
            continue
        if not all(order in moments for order in requirements):
            continue
        numerator = moments[requirements[1]]
        denominator = mean_m0 if name in ('mu_proxy', 'sigma_proxy') else m0
        valid = np.isfinite(m0) & np.isfinite(numerator) & np.isfinite(denominator) & (denominator > 0)
        result = np.full(m0.shape, np.nan)
        with np.errstate(divide='ignore', invalid='ignore', over='ignore'):
            np.divide(numerator, denominator, out=result, where=valid)
            if name in ('f_rms', 'sigma_proxy'):
                result[result < 0] = np.nan
                np.sqrt(result, out=result)
        result[~np.isfinite(result)] = np.nan
        maps[name] = result
    return maps


def inpaint_estimator(image, combined_mask, radius=INPAINT_RADIUS):
    """Fill ROI union and nonfinite pixels using only finite background support."""
    import cv2

    if not np.isfinite(radius) or radius <= 0:
        raise ValueError('Inpainting radius must be finite and positive.')
    masked = combined_mask | ~np.isfinite(image)
    if masked.all():
        return np.full(image.shape, np.nan)
    if not masked.any():
        return image.copy()
    source = np.where(masked, 0, image).astype(np.float32)
    filled = cv2.inpaint(source, masked.astype(np.uint8), radius, cv2.INPAINT_TELEA)
    # Preserve the original precision and values outside the filled region.
    return np.where(masked, filled, image).astype(np.float64)


def estimator_difference(image, background):
    """Simple subtraction; kept separate for future difference schemes."""
    return image - background


def signed_quadratic_difference(image, background):
    """Signed square root of the absolute difference of squared values."""
    return np.sign(image - background) * np.sqrt(np.abs(image ** 2 - background ** 2))


def trace_payload(values, parameters, dataset):
    stride = parameters.get('batch_stride')
    timed = isinstance(stride, (int, float)) and np.isfinite(stride) and stride > 0
    time = np.arange(values.shape[1], dtype=float)
    if timed:
        time *= stride / float(parameters['sampling_freq'])
    return dict(values=values, time=time, timed=timed, dataset=dataset)


def load_band_signals(handle, parameters, band, masks, shape, radius,
                      quantities=None, background_quantities=None, progress=True):
    """Stream aligned moments, keeping ROI curves and temporal background means."""
    quantities = set((*SIGNAL_REQUIREMENTS, 'moment1') if quantities is None else quantities)
    background_quantities = (set(SIGNAL_REQUIREMENTS) if background_quantities is None
                             else set(background_quantities))
    requirements = {'moment1': (1,), **SIGNAL_REQUIREMENTS}
    orders = {order for name in quantities for order in requirements[name]}
    parts = {order: matching_moment_parts(handle, parameters, band, order) for order in orders}
    names = {order: ' + '.join(selected) for order, selected in parts.items()}
    components = {order: [handle[name] for name in selected]
                  for order, selected in parts.items() if selected}
    datasets = {order: selected[0] for order, selected in components.items()}
    for order, selected in components.items():
        for data in selected:
            if data.ndim != 3 or data.shape[1:] != shape or data.shape[0] == 0:
                raise ValueError(f'{handle.filename}: band {band}, {names[order]} must have shape '
                                 f'(nt, {shape[0]}, {shape[1]}).')
    if len({data.shape for selected in components.values() for data in selected}) > 1:
        raise ValueError(f'{handle.filename}: band {band} has incompatible moment shapes: '
                         + ', '.join(f'{names[o]}={d.shape}' for o, d in datasets.items()))
    moment_curves = {order: np.full((len(masks), data.shape[0]), np.nan)
                     for order, data in datasets.items()
                     if order in (0, 1) and f'moment{order}' in quantities}
    available = [name for name, required in SIGNAL_REQUIREMENTS.items()
                 if name in quantities and all(order in datasets for order in required)]
    nt = next(iter(datasets.values())).shape[0] if datasets else 0
    raw = {name: np.full((len(masks), nt), np.nan) for name in available}
    backgrounds = {name: np.full((len(masks), nt), np.nan)
                   for name in available if name in background_quantities}
    corrected = {name: np.full((len(masks), nt), np.nan) for name in backgrounds}
    background_sums = {name: np.zeros(shape, dtype=np.float64) for name in backgrounds}
    background_counts = {name: np.zeros(shape, dtype=np.int64) for name in backgrounds}
    if 'sigma_proxy' in backgrounds:
        corrected['v_proxy'] = np.full((len(masks), nt), np.nan)
    combined_mask = np.zeros(shape, dtype=bool)
    for mask in masks:
        if mask is not None:
            combined_mask |= mask
    for t in tqdm(range(nt), desc=f'Compute {band[0]:g}-{band[1]:g} Hz',
                  unit='frame', disable=not progress):
        moments = {}
        for order, selected in components.items():
            image = np.array(selected[0][t], dtype=np.float64, copy=True)
            for data in selected[1:]:
                image += np.asarray(data[t], dtype=np.float64)
            moments[order] = image
        for order, values in moment_curves.items():
            values[:, t] = roi_means(moments[order], masks)
        maps = estimator_maps(moments, quantities)
        if 0 in moments and 'moment0' in quantities:
            maps['moment0'] = moments[0]
        for name, image in maps.items():
            raw[name][:, t] = roi_means(image, masks)
            if name not in background_quantities:
                continue
            background = inpaint_estimator(image, combined_mask, radius)
            finite = np.isfinite(background)
            background_sums[name] += np.where(finite, background, 0)
            background_counts[name] += finite
            backgrounds[name][:, t] = roi_means(background, masks)
            corrected[name][:, t] = roi_means(estimator_difference(image, background), masks)
            if name == 'sigma_proxy':
                corrected['v_proxy'][:, t] = roi_means(
                    signed_quadratic_difference(image, background), masks)
    traces = {order: trace_payload(values, parameters, names[order])
              for order, values in moment_curves.items()}
    raw = {name: trace_payload(values, parameters, name) for name, values in raw.items()}
    backgrounds = {name: trace_payload(values, parameters, name) for name, values in backgrounds.items()}
    corrected = {name: trace_payload(values, parameters, name) for name, values in corrected.items()}
    background_images = {}
    for name, total in background_sums.items():
        background_images[name] = np.full(shape, np.nan)
        np.divide(total, background_counts[name], out=background_images[name],
                  where=background_counts[name] > 0)
    return traces, raw, corrected, backgrounds, background_images


def fold_spectrum(values, fs):
    """Fold signed FFT power, counting DC and even-length Nyquist once."""
    n = len(values)
    folded = np.array(values[:n // 2 + 1], dtype=np.float64, copy=True)
    paired = (n - 1) // 2
    if paired:
        folded[1:paired + 1] += values[-paired:][::-1]
    return np.arange(n // 2 + 1) * (fs / n), folded


def load_recording(filepath, mask_paths, bands, mode='moment0', inpaint_radius=INPAINT_RADIUS,
                   cache_dir=CACHE_DIR, plots=None, progress=True, refetch=False):
    validate_bands(bands)
    if not np.isfinite(inpaint_radius) or inpaint_radius <= 0:
        raise ValueError('Inpainting radius must be finite and positive.')
    if mode not in MODES:
        raise ValueError(f'Unknown moment mode: {mode}')
    selected = selected_plots(plots)
    quantities = {PLOT_SIGNALS[name][0] for name in selected if name in PLOT_SIGNALS}
    background_quantities = {PLOT_SIGNALS[name][0] for name in selected
                             if name in PLOT_SIGNALS and PLOT_SIGNALS[name][1] != 'raw'}
    requirements = {'moment1': (1,), **SIGNAL_REQUIREMENTS}
    orders = {order for name in quantities for order in requirements[name]}
    need_spectrum = bool(selected & {'images', 'spectra'})
    path = resolve_h5(filepath)
    with open_recording_datasets(path, bands, cache_dir, orders=orders,
                                  need_spectrum=need_spectrum, progress=progress,
                                  refetch=refetch) as handle:
        parameters = json.loads(handle['HD_parameters'][()])
        fs, skip = effective_sampling_frequency(parameters)
        spectrum = handle['averaged_spectrogram'] if need_spectrum else None
        spectrum_shape = (spectrum.shape if need_spectrum else
                          tuple(handle['spectrum_shape']) if 'spectrum_shape' in handle else
                          handle['averaged_spectrogram'].shape)
        if len(spectrum_shape) != 3 or min(spectrum_shape) == 0:
            raise ValueError(f'{path}: averaged_spectrogram must be (nf, ny, nx).')
        shape = spectrum_shape[1:]
        masks = [load_mask(p, shape) if p is not None else None for p in mask_paths]
        frequency = np.fft.fftfreq(spectrum_shape[0], d=1 / spectrum_shape[0]).round() * fs / spectrum_shape[0]
        selections = [(np.abs(frequency) >= low) & (np.abs(frequency) < high)
                      & (frequency != 0) & band_within_nyquist((low, high), fs)
                      for low, high in bands]
        images = [np.zeros(shape, dtype=np.float64) for _ in bands]
        roi_spectra = np.full((len(masks), spectrum_shape[0]), np.nan)
        order = 1 if mode == 'moment1_absolutehz' else int(mode[-1])
        for k in tqdm(range(len(frequency)) if need_spectrum else (),
                      desc='Compute spectra/images', unit='bin', disable=not progress):
            f = frequency[k]
            plane = np.asarray(spectrum[k], dtype=np.float64)
            weight = abs(f) if mode == 'moment1_absolutehz' else f ** order
            for image, selection in zip(images, selections):
                if 'images' in selected and selection[k]:
                    image += plane * weight
            for r, mask in enumerate(masks):
                if 'spectra' in selected and mask is not None:
                    roi_spectra[r, k] = plane[mask].mean()
        traces, moment1_traces = [], []
        estimator_traces = {name: [] for name in SIGNAL_REQUIREMENTS}
        background_traces = {name: [] for name in SIGNAL_REQUIREMENTS}
        background_images = {name: [] for name in SIGNAL_REQUIREMENTS}
        corrected_traces = {name: [] for name in (*SIGNAL_REQUIREMENTS, 'v_proxy')}
        band_results = {}
        for band in bands:
            key = tuple(band)
            if not band_within_nyquist(band, fs):
                band_results[key] = ({}, {}, {}, {}, {})
            elif key not in band_results:
                band_results[key] = load_band_signals(
                    handle, parameters, band, masks, shape, inpaint_radius,
                    quantities, background_quantities, progress)
            moments, raw, corrected, backgrounds, mean_backgrounds = band_results[key]
            traces.append(moments.get(0))
            moment1_traces.append(moments.get(1))
            for name in SIGNAL_REQUIREMENTS:
                estimator_traces[name].append(raw.get(name))
                background_traces[name].append(backgrounds.get(name))
                background_images[name].append(mean_backgrounds.get(name))
                corrected_traces[name].append(corrected.get(name))
            corrected_traces['v_proxy'].append(corrected.get('v_proxy'))
    return dict(path=path, label=Path(filepath).stem, fs=fs, skip=skip,
                original_fs=float(parameters['sampling_freq']), images=images,
                mask_paths=list(mask_paths), masks=masks,
                selections=selections, traces=traces,
                moment1_traces=moment1_traces, estimator_traces=estimator_traces,
                corrected_traces=corrected_traces,
                background_traces=background_traces,
                background_images=background_images,
                spectra=[fold_spectrum(values, fs) for values in roi_spectra])


def row_label(entry):
    label = f"{entry['label']}\nfs_eff={entry['fs']:.10g} Hz"
    if entry['skip'] != 1:
        label += f"\nsubsampled: {entry['original_fs']:.10g}/{entry['skip']:g}"
    return label


def plot_signal_grid(entries, bands, roi_labels, series, title, ylabel):
    """Plot ROI curves for one quantity, with recordings in rows and bands in columns."""
    import matplotlib.pyplot as plt

    figure, axes = plt.subplots(len(entries), len(bands), squeeze=False,
        figsize=(4.5 * len(bands), 3.2 * len(entries)), layout='constrained')
    for i, entry in enumerate(entries):
        for j, (low, high) in enumerate(bands):
            ax = axes[i, j]
            if not band_within_nyquist((low, high), entry['fs']):
                ax.set_axis_off()
                continue
            ax.set_title(f'{low:g} <= |f| < {high:g} Hz')
            trace = series(entry)[j]
            if trace is None:
                ax.text(.5, .5, 'Required moment datasets unavailable', ha='center',
                        wrap=True, transform=ax.transAxes)
                ax.set_xlabel('Time unavailable')
            else:
                for r, label in enumerate(roi_labels):
                    values = trace['values'][r]
                    suffix = (' (mask unavailable)' if entry['mask_paths'][r] is None else
                              ' (no valid values / background support)' if not np.isfinite(values).any() else '')
                    ax.plot(trace['time'], values, color=roi_color(label, r),
                            label=Path(label).stem + suffix)
                ax.set_xlabel('Elapsed batch-start time (s)' if trace['timed'] else 'Sample index')
            ax.set_ylabel((row_label(entry) + '\n' if j == 0 else '') + ylabel)
            ax.grid(True)
    figure.suptitle(title)
    return figure


def plot_roi_regions(entries, roi_labels):
    """Show each acquisition's colored ROI masks on black."""
    import matplotlib.pyplot as plt
    from matplotlib.colors import to_rgb

    figure, axes = plt.subplots(len(entries), len(roi_labels), squeeze=False,
        figsize=(4 * len(roi_labels), 3.5 * len(entries)), layout='constrained')
    for i, entry in enumerate(entries):
        for r, label in enumerate(roi_labels):
            ax = axes[i, r]
            rgb = np.zeros((*entry['images'][0].shape, 3), dtype=float)
            mask = entry['masks'][r]
            if mask is not None:
                rgb[mask] = to_rgb(roi_color(label, r))
            ax.imshow(rgb, origin='upper', interpolation='nearest')
            if mask is None:
                ax.text(.5, .5, 'ROI mask unavailable', ha='center',
                        transform=ax.transAxes, bbox=dict(facecolor='white', edgecolor='none'))
            ax.set_title(Path(label).stem)
            ax.set_xlabel('x (pixel)')
            ax.set_ylabel((row_label(entry) + '\n' if r == 0 else '') + 'y (pixel)')
    figure.suptitle('ROI masks; acquisitions × ROI labels')
    return figure


def plot_background_images(entries, bands, name):
    """Show temporally averaged inpainted maps, sharing color limits per band."""
    import matplotlib.pyplot as plt

    figure, axes = plt.subplots(len(entries), len(bands), squeeze=False,
        figsize=(4.5 * len(bands), 3.5 * len(entries)), layout='constrained')
    for j, (low, high) in enumerate(bands):
        images = [entry.get('background_images', {}).get(name, [None] * len(bands))[j]
                  if band_within_nyquist((low, high), entry['fs']) else None
                  for entry in entries]
        finite = [image[np.isfinite(image)] for image in images if image is not None]
        finite = [values for values in finite if values.size]
        vmin = min((values.min() for values in finite), default=0)
        vmax = max((values.max() for values in finite), default=1)
        if vmax == vmin:
            vmax = vmin + 1
        for i, (entry, image) in enumerate(zip(entries, images)):
            ax = axes[i, j]
            if not band_within_nyquist((low, high), entry['fs']):
                ax.set_axis_off()
                continue
            ax.set_title(f'{low:g} <= |f| < {high:g} Hz')
            if image is None or not np.isfinite(image).any():
                ax.text(.5, .5, 'Mean background unavailable', ha='center',
                        transform=ax.transAxes)
            else:
                artist = ax.imshow(image, origin='upper', cmap='viridis', vmin=vmin, vmax=vmax)
                figure.colorbar(artist, ax=ax,
                    label=f'{name} (raw units)' if name == 'moment0' else f'{name} (Hz)')
            ax.set_xlabel('x (pixel)')
            ax.set_ylabel((row_label(entry) + '\n' if j == 0 else '') + 'y (pixel)')
    figure.suptitle(f'{name}: temporal mean of Telea-inpainted images')
    return figure


def plot_figures(entries, bands, mask_paths, mode='moment0', scale='loglog', plots=None):
    """Build only requested figures; None retains the full programmatic API."""
    import matplotlib.pyplot as plt

    if not entries or not mask_paths:
        raise ValueError('At least one recording and one ROI mask are required.')
    if scale not in ('linear', 'loglog'):
        raise ValueError('Spectrum scale must be linear or loglog.')
    selected = selected_plots(plots)
    entries = sorted(entries, key=lambda e: -e['fs'])
    rows, columns = len(entries), len(bands)
    figures = {}
    if 'images' in selected:
        figure, axes = plt.subplots(rows, columns, squeeze=False,
            figsize=(4.5 * columns, 3.5 * rows), layout='constrained')
        for j, (low, high) in enumerate(bands):
            finite = [e['images'][j][np.isfinite(e['images'][j])] for e in entries
                      if e['selections'][j].any()]
            finite = [a for a in finite if a.size]
            vmin = min((a.min() for a in finite), default=0)
            vmax = max((a.max() for a in finite), default=1)
            if mode == 'moment1':
                vmax = max(abs(vmin), abs(vmax)) or 1
                vmin = -vmax
            elif vmax == vmin:
                vmax = vmin + 1
            for i, entry in enumerate(entries):
                ax = axes[i, j]
                if not band_within_nyquist((low, high), entry['fs']):
                    ax.set_axis_off()
                    continue
                ax.set_title(f'{low:g} <= |f| < {high:g} Hz' +
                    (f"\ntruncated at Nyquist {entry['fs'] / 2:g} Hz"
                     if high > entry['fs'] / 2 else ''))
                if entry['selections'][j].any():
                    artist = ax.imshow(entry['images'][j], origin='upper',
                        cmap='RdBu_r' if mode == 'moment1' else 'gray', vmin=vmin, vmax=vmax)
                    figure.colorbar(artist, ax=ax, label=f'Raw {mode}')
                else:
                    ax.text(.5, .5, 'No nonzero frequency bins', ha='center', transform=ax.transAxes)
                ax.set_xlabel('x (pixel)')
                ax.set_ylabel((row_label(entry) + '\n' if j == 0 else '') + 'y (pixel)')
        figure.suptitle(f'Raw {mode}; DC excluded; shared color scale per band')
        figures['moment_images'] = figure
    if 'spectra' in selected:
        figure, axes = plt.subplots(rows, 1, squeeze=False, sharex=True,
            figsize=(8, 3.2 * rows), layout='constrained')
        for i, entry in enumerate(entries):
            ax = axes[i, 0]
            if scale == 'loglog':
                ax.set_xscale('log')
                ax.set_yscale('log')
            for r, label in enumerate(mask_paths):
                frequency, power = entry['spectra'][r]
                valid = np.isfinite(power) & (frequency > 0)
                if scale == 'loglog':
                    valid &= power > 0
                if valid.any():
                    ax.plot(frequency[valid], power[valid], color=roi_color(label, r))
            ax.set_ylabel(row_label(entry) + '\nRaw folded ROI power')
            ax.grid(True, which='both')
        axes[-1, 0].set_xlabel('|Frequency| (Hz)')
        figure.suptitle('ROI spectra; positive and negative power summed')
        figures['roi_spectra'] = figure
    if 'regions' in selected:
        figures['roi_regions'] = plot_roi_regions(entries, mask_paths)
    for key, (name, variant) in PLOT_SIGNALS.items():
        if key not in selected:
            continue
        if variant == 'background_image':
            figures[f'{name}_inpainted_background_image'] = plot_background_images(entries, bands, name)
            continue
        if name == 'moment1' and not any(t is not None for e in entries for t in e['moment1_traces']):
            continue
        units = ' (raw moment0 units)' if name == 'moment0' else ' (Hz)'
        if variant == 'raw':
            if name in ('moment0', 'moment1'):
                order = int(name[-1])
                series = lambda entry, order=order: entry['traces' if order == 0 else 'moment1_traces']
                title = f'ROI means of saved band {name} time series'
                ylabel = f'ROI mean {name}'
                filename = f'roi_{name}_time_traces'
            else:
                series = lambda entry, name=name: entry['estimator_traces'][name]
                title = f'{name}: pixelwise estimator averaged within each ROI'
                ylabel = f'ROI mean {name} (Hz)'
                filename = f'roi_{name}'
        elif variant == 'quadratic_corrected':
            series = lambda entry: entry['corrected_traces'].get('v_proxy', [None] * len(bands))
            title = 'v_proxy: signed quadratic difference of sigma_proxy and Telea background; ROI mean'
            ylabel = 'ROI mean v_proxy (Hz)'
            filename = 'roi_v_proxy'
        elif variant == 'corrected':
            series = lambda entry, name=name: entry['corrected_traces'][name]
            title = f'{name} minus Telea-inpainted background: ROI mean'
            ylabel = 'ROI mean difference' + units
            filename = f'roi_{name}_minus_inpainted'
        else:
            series = lambda entry, name=name: entry['background_traces'][name]
            title = f'{name}: Telea-inpainted background averaged within each ROI'
            ylabel = f'ROI mean background {name}' + units
            filename = f'roi_{name}_inpainted_background'
        figures[filename] = plot_signal_grid(entries, bands, mask_paths, series, title, ylabel)
    return figures


def save_figures(figures, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, figure in figures.items():
        for extension in ('png', 'eps'):
            path = output_dir / f'{name}.{extension}'
            figure.savefig(path, dpi=200, bbox_inches='tight')
            paths.append(path)
    return paths


def _write_result_node(parent, name, value):
    """Store numeric arrays directly, preserving nested plotting payload types."""
    if isinstance(value, (dict, list, tuple)) or value is None:
        node = parent.create_group(name)
        node.attrs['kind'] = ('none' if value is None else 'dict' if isinstance(value, dict)
                              else 'tuple' if isinstance(value, tuple) else 'list')
        if value is not None:
            items = value.items() if isinstance(value, dict) else enumerate(value)
            for key, item in items:
                _write_result_node(node, str(key), item)
    elif isinstance(value, (str, Path)):
        node = parent.create_dataset(name, data=str(value), dtype=h5py.string_dtype('utf-8'))
        node.attrs['kind'] = 'path' if isinstance(value, Path) else 'str'
    else:
        node = parent.create_dataset(name, data=value)
        node.attrs['kind'] = 'array' if isinstance(value, np.ndarray) else 'scalar'


def _read_result_node(node):
    kind = node.attrs['kind']
    if kind == 'none':
        return None
    if kind == 'dict':
        return {key: _read_result_node(child) for key, child in node.items()}
    if kind in ('list', 'tuple'):
        values = [_read_result_node(node[str(i)]) for i in range(len(node))]
        return tuple(values) if kind == 'tuple' else values
    if kind in ('path', 'str'):
        value = node.asstr()[()]
        return Path(value) if kind == 'path' else value
    return node[()]


def save_results(path, entries, bands, roi_labels, mode):
    """Persist all raw plotting data; replace the previous file only on success."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.h5', delete=False) as file:
            temporary = Path(file.name)
        with h5py.File(temporary, 'w') as handle:
            handle.attrs['recording_moments_version'] = 1
            for name, value in dict(entries=entries, bands=bands, roi_labels=roi_labels,
                                    mode=mode).items():
                _write_result_node(handle, name, value)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def load_results(path):
    """Load a self-contained snapshot without opening any source recordings."""
    with h5py.File(path, 'r') as handle:
        if handle.attrs.get('recording_moments_version') != 1:
            raise ValueError(f'{path}: unsupported recording moments results format.')
        return {name: _read_result_node(handle[name])
                for name in ('entries', 'bands', 'roi_labels', 'mode')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('filepaths', nargs='*', help='Recording or direct H5 paths')
    mask_group = parser.add_mutually_exclusive_group()
    mask_group.add_argument('--mask', action='append', help='Shared PNG ROI mask; repeat for each ROI')
    mask_group.add_argument('--mask-set', nargs='+', action='append', metavar='PNG',
                            help='Masks for one recording; repeat in recording input order')
    parser.add_argument('--roi-tag', action='append', help='ROI filename tag; repeat to replace default tags')
    parser.add_argument('--band', nargs=2, type=float, action='append', metavar=('LOW', 'HIGH'))
    parser.add_argument('--moment', choices=MODES, default=MOMENT_MODE)
    parser.add_argument('--scale', choices=('linear', 'loglog'), default=SPECTRUM_SCALE)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--plot_only', '--plot-only', action='store_true',
                        help='Plot only from OUTPUT_DIR/res.h5 without recomputing')
    cache_group = parser.add_mutually_exclusive_group()
    cache_group.add_argument('--cache-dir', type=Path, default=CACHE_DIR,
                             help='Local uncompressed NPY dataset cache (default: %(default)s)')
    cache_group.add_argument('--no-cache', action='store_true', help='Read source H5 without caching')
    parser.add_argument('--refetch', action='store_true',
                        help='Explicitly refresh cached datasets from each source H5')
    parser.add_argument('--inpaint-radius', type=float, default=INPAINT_RADIUS,
                        help='Telea inpainting radius in pixels (default: %(default)s)')
    plot_group = parser.add_mutually_exclusive_group()
    plot_group.add_argument('--plots', nargs='+', choices=PLOT_CHOICES, default=PLOT_CHOICES,
                            help='Figures to save (default: all; results always contain all data)')
    plot_group.add_argument('--all-plots', action='store_true', help='Save every plot (the default)')
    display_group = parser.add_mutually_exclusive_group()
    display_group.add_argument('--show', action='store_true', help='Display saved plots interactively')
    display_group.add_argument('--no-show', action='store_true', help='Save only (the default)')
    parser.add_argument('--no-progress', action='store_true', help='Hide progress bars')
    args = parser.parse_args(argv)
    paths, masks, bands = args.filepaths or FILEPATHS, args.mask or MASK_PATHS, args.band or FREQUENCY_BANDS_HZ
    if not paths and not args.plot_only:
        parser.error('Supply at least one recording, or edit FILEPATHS.')
    try:
        plots = None if args.all_plots else args.plots
        if not args.show:
            import matplotlib
            matplotlib.use('Agg')
        output = args.output_dir or Path.cwd() / 'outputs' / 'spectrogram moments figures'
        results_path = output / 'res.h5'
        if not args.plot_only:
            validate_bands(bands)
            if not np.isfinite(args.inpaint_radius) or args.inpaint_radius <= 0:
                raise ValueError('Inpainting radius must be finite and positive.')
            mask_sets = args.mask_set
            if mask_sets is None and args.mask is None and MASK_PATHS_BY_RECORDING:
                configured = {Path(p).expanduser().resolve(): values
                              for p, values in MASK_PATHS_BY_RECORDING.items()}
                mask_sets = []
                for path in paths:
                    key = Path(path).expanduser().resolve()
                    if key not in configured:
                        raise ValueError(f'No masks configured for recording {path}.')
                    mask_sets.append(configured[key])
            aligned_masks, roi_labels = prepare_mask_sets(paths, masks, mask_sets, args.roi_tag or ROI_TAGS)
            entries = []
            for path, recording_masks in zip(paths, aligned_masks):
                print(f'Loading {path}', flush=True)
                entries.append(load_recording(path, recording_masks, bands, args.moment,
                    args.inpaint_radius, cache_dir=None if args.no_cache else args.cache_dir,
                    plots=None, progress=not args.no_progress, refetch=args.refetch))
            save_results(results_path, entries, bands, roi_labels, args.moment)
            print(f'Saved {results_path}', flush=True)
        results = load_results(results_path)
        figures = plot_figures(results['entries'], results['bands'], results['roi_labels'],
                               results['mode'], args.scale, plots=plots)
        for path in save_figures(figures, output):
            print(f'Saved {path}')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    import matplotlib.pyplot as plt
    if not args.show:
        for figure in figures.values():
            plt.close(figure)
    else:
        plt.show()


if __name__ == '__main__':
    main()
