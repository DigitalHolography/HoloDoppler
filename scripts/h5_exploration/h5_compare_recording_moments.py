"""Save and display raw band moments, ROI time traces, and ROI spectra.

Edit the startup lists below, or run, for example::

    python scripts/h5_exploration/h5_compare_recording_moments.py a.cine b.holo \
        --mask artery.png --mask background.png --band 1000 5000 --band 5000 10000

Use --moment moment1_absolutehz for absolute-frequency weighting, --scale linear
for linear spectra, and --no-show for batch exports. Bands are in Hz. Output
defaults to outputs/spectrogram moments figures under the current working
directory. Any nonzero PNG pixel selects ROI.
Stored spectra are assumed to be in unshifted FFT order (frequency, y, x).
Band images use strict low < |f| < high bounds, matching the default pipeline.

For masks adjusted separately for each recording, repeat --mask-set in the
same order as the recording inputs, for example (one command line)::

    python scripts/h5_exploration/h5_compare_recording_moments.py a.cine b.holo
        --mask-set a_retinal_arteries.png a_retinal_veins.png
        --mask-set b_retinal_veins.png b_retinal_arteries.png --band 1000 5000

Mask order within each set does not matter: filename tags identify the ROI.
Default tags are retinal_arteries, retinal_veins, and choroidal_arteries.
Use repeated --roi-tag options for custom tags. Missing ROIs are marked as
unavailable; duplicate or ambiguous tag matches are rejected.
"""

import argparse
import json
from pathlib import Path
import re

import h5py
import numpy as np
from PIL import Image

try:
    from scripts.h5_exploration.h5_spectra_normalization import effective_sampling_frequency
except ModuleNotFoundError:
    from h5_spectra_normalization import effective_sampling_frequency


FILEPATHS = [
    r"Z:\261119_111kHz\261012_AUZ_37kHz_2.cine",
    r"Z:\261119_111kHz\261012_AUZ_74kHz_2.cine",
    r"Z:\261119_111kHz\261012_AUZ_111kHz_2.cine"
]
MASK_PATHS = []
# Optional mapping from recording path to its own list of PNG masks. When used,
# supply an entry for every recording in FILEPATHS. Example:
MASK_PATHS_BY_RECORDING = {
    r"Z:\261119_111kHz\261012_AUZ_37kHz_2.cine" : [
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\37_retinal_veins.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\37_retinal_arteries.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\37_choroidal_arteries.png",
    ],
    r"Z:\261119_111kHz\261012_AUZ_74kHz_2.cine" : [
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\74_retinal_veins.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\74_retinal_arteries.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\74_choroidal_arteries.png",

    ],
    r"Z:\261119_111kHz\261012_AUZ_111kHz_2.cine" : [
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\111_choroidal_arteries.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\111_retinal_arteries.png",
        r"C:\Users\Ivashka\Pictures\sampling_rate\masks\111_retinal_veins.png"
    ]
}
ROI_TAGS = ['retinal_arteries', 'retinal_veins', 'choroidal_arteries']
FREQUENCY_BANDS_HZ = [[1000,6000], [1000,6000], [6000,18500], [18500,37000], [37000,51000]]
MOMENT_MODE = 'moment0'
SPECTRUM_SCALE = 'loglog'
MODES = ('moment0', 'moment1', 'moment2', 'moment1_absolutehz')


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


def matching_moment(handle, parameters, band):
    """Match numeric bounds, never assume that the range index is zero."""
    low, high = band
    for name in sorted(handle):
        match = re.fullmatch(r'moment0_range_\d+_([^_]+)_([^_]+)', name)
        if match:
            try:
                bounds = tuple(map(float, match.groups()))
            except ValueError:
                continue
            if bounds == (low, high):
                return name
    if 'moment0' in handle:
        try:
            bounds = (float(parameters['low_freq']), float(parameters['high_freq']))
        except (KeyError, TypeError, ValueError):
            return None
        if bounds == (low, high):
            return 'moment0'
    return None


def fold_spectrum(values, fs):
    """Fold signed FFT power, counting DC and even-length Nyquist once."""
    n = len(values)
    folded = np.array(values[:n // 2 + 1], dtype=np.float64, copy=True)
    paired = (n - 1) // 2
    if paired:
        folded[1:paired + 1] += values[-paired:][::-1]
    return np.arange(n // 2 + 1) * (fs / n), folded


def load_recording(filepath, mask_paths, bands, mode='moment0'):
    validate_bands(bands)
    if mode not in MODES:
        raise ValueError(f'Unknown moment mode: {mode}')
    path = resolve_h5(filepath)
    with h5py.File(path, 'r') as handle:
        parameters = json.loads(handle['HD_parameters'][()])
        fs, skip = effective_sampling_frequency(parameters)
        spectrum = handle['averaged_spectrogram']
        if spectrum.ndim != 3 or min(spectrum.shape) == 0:
            raise ValueError(f'{path}: averaged_spectrogram must be (nf, ny, nx).')
        shape = spectrum.shape[1:]
        masks = [load_mask(p, shape) if p is not None else None for p in mask_paths]
        frequency = np.fft.fftfreq(spectrum.shape[0], d=1 / fs)
        selections = [(np.abs(frequency) > low) & (np.abs(frequency) < high)
                      & (frequency != 0) for low, high in bands]
        images = [np.zeros(shape, dtype=np.float64) for _ in bands]
        roi_spectra = np.full((len(masks), spectrum.shape[0]), np.nan)
        order = 1 if mode == 'moment1_absolutehz' else int(mode[-1])
        for k, f in enumerate(frequency):
            plane = np.asarray(spectrum[k], dtype=np.float64)
            weight = abs(f) if mode == 'moment1_absolutehz' else f ** order
            for image, selection in zip(images, selections):
                if selection[k]:
                    image += plane * weight
            for r, mask in enumerate(masks):
                if mask is not None:
                    roi_spectra[r, k] = plane[mask].mean()
        traces = []
        for band in bands:
            name = matching_moment(handle, parameters, band)
            if name is None:
                traces.append(None)
                continue
            data = handle[name]
            if data.ndim != 3 or data.shape[1:] != shape or data.shape[0] == 0:
                raise ValueError(f'{path}: {name} must have shape (nt, {shape[0]}, {shape[1]}).')
            values = np.full((len(masks), data.shape[0]), np.nan)
            for t in range(data.shape[0]):
                plane = np.asarray(data[t], dtype=np.float64)
                for r, mask in enumerate(masks):
                    if mask is not None:
                        values[r, t] = plane[mask].mean()
            stride = parameters.get('batch_stride')
            timed = (isinstance(stride, (int, float)) and np.isfinite(stride) and stride > 0)
            time = np.arange(data.shape[0], dtype=float)
            if timed:
                time *= stride / float(parameters['sampling_freq'])
            traces.append(dict(values=values, time=time, timed=timed, dataset=name))
    return dict(path=path, label=Path(filepath).stem, fs=fs, skip=skip,
                original_fs=float(parameters['sampling_freq']), images=images,
                mask_paths=list(mask_paths),
                selections=selections, traces=traces,
                spectra=[fold_spectrum(values, fs) for values in roi_spectra])


def row_label(entry):
    label = f"{entry['label']}\nfs_eff={entry['fs']:.10g} Hz"
    if entry['skip'] != 1:
        label += f"\nsubsampled: {entry['original_fs']:.10g}/{entry['skip']:g}"
    return label


def plot_figures(entries, bands, mask_paths, mode='moment0', scale='loglog'):
    """The third argument supplies common ROI labels (or legacy mask paths)."""
    import matplotlib.pyplot as plt

    if not entries or not mask_paths:
        raise ValueError('At least one recording and one ROI mask are required.')
    if scale not in ('linear', 'loglog'):
        raise ValueError('Spectrum scale must be linear or loglog.')
    entries = sorted(entries, key=lambda e: -e['fs'])
    rows, columns = len(entries), len(bands)
    image_fig, image_axes = plt.subplots(rows, columns, squeeze=False,
        figsize=(4.5 * columns, 3.5 * rows), layout='constrained')
    trace_fig, trace_axes = plt.subplots(rows, columns, squeeze=False,
        figsize=(4.5 * columns, 3.2 * rows), layout='constrained')
    spectrum_fig, spectrum_axes = plt.subplots(rows, len(mask_paths), squeeze=False,
        figsize=(4.5 * len(mask_paths), 3.2 * rows), layout='constrained')
    colors = [plt.get_cmap('tab20')(r % 20) for r in range(len(mask_paths))]
    for j, (low, high) in enumerate(bands):
        finite = [e['images'][j][np.isfinite(e['images'][j])] for e in entries
                  if e['selections'][j].any()]
        finite = [a for a in finite if a.size]
        vmin = min((a.min() for a in finite), default=0)
        vmax = max((a.max() for a in finite), default=1)
        signed = mode == 'moment1'
        if signed:
            vmax = max(abs(vmin), abs(vmax)) or 1
            vmin = -vmax
        elif vmax == vmin:
            vmax = vmin + 1
        for i, entry in enumerate(entries):
            ax, tx = image_axes[i, j], trace_axes[i, j]
            title = f'{low:g} < |f| < {high:g} Hz'
            ax.set_title(title + (f"\ntruncated at Nyquist {entry['fs'] / 2:g} Hz"
                                  if high > entry['fs'] / 2 else ''))
            if entry['selections'][j].any():
                artist = ax.imshow(entry['images'][j], origin='upper',
                    cmap='RdBu_r' if signed else 'gray', vmin=vmin, vmax=vmax)
                image_fig.colorbar(artist, ax=ax, label=f'Raw {mode}')
            else:
                ax.text(.5, .5, 'No nonzero frequency bins', ha='center', transform=ax.transAxes)
            ax.set_xlabel('x (pixel)')
            ax.set_ylabel((row_label(entry) + '\n' if j == 0 else '') + 'y (pixel)')
            tx.set_title(title)
            trace = entry['traces'][j]
            if trace is None:
                tx.text(.5, .5, 'Matching moment0 band unavailable', ha='center',
                        wrap=True, transform=tx.transAxes)
                tx.set_xlabel('Time unavailable')
            else:
                for r, path in enumerate(mask_paths):
                    missing = entry['mask_paths'][r] is None
                    tx.plot(trace['time'], trace['values'][r], color=colors[r],
                            label=Path(path).stem + (' (mask unavailable)' if missing else ''))
                tx.set_xlabel('Elapsed batch-start time (s)' if trace['timed'] else 'Sample index')
                tx.legend(fontsize=8, framealpha=1)
            tx.set_ylabel((row_label(entry) + '\n' if j == 0 else '') + 'ROI mean moment0')
            tx.grid(True)
    for i, entry in enumerate(entries):
        for r, path in enumerate(mask_paths):
            ax = spectrum_axes[i, r]
            frequency, power = entry['spectra'][r]
            valid = np.isfinite(power)
            if scale == 'loglog':
                valid &= (frequency > 0) & (power > 0)
                ax.set_xscale('log')
                ax.set_yscale('log')
            if valid.any():
                ax.plot(frequency[valid], power[valid], color=colors[r])
            else:
                message = ('ROI mask unavailable' if entry['mask_paths'][r] is None
                           else 'No plottable spectrum values')
                ax.text(.5, .5, message, ha='center', transform=ax.transAxes)
            ax.set_title(Path(path).stem)
            ax.set_xlabel('|Frequency| (Hz)')
            ax.set_ylabel((row_label(entry) + '\n' if r == 0 else '') + 'Raw folded ROI power')
            ax.grid(True, which='both')
    image_fig.suptitle(f'Raw {mode}; DC excluded; shared color scale per band')
    trace_fig.suptitle('ROI means of saved band moment0 time series')
    spectrum_fig.suptitle('ROI spectra; positive and negative power summed')
    return dict(moment_images=image_fig, roi_time_traces=trace_fig, roi_spectra=spectrum_fig)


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
    parser.add_argument('--no-show', action='store_true')
    args = parser.parse_args(argv)
    paths, masks, bands = args.filepaths or FILEPATHS, args.mask or MASK_PATHS, args.band or FREQUENCY_BANDS_HZ
    if not paths:
        parser.error('Supply at least one recording, or edit FILEPATHS.')
    try:
        validate_bands(bands)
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
        if args.no_show:
            import matplotlib
            matplotlib.use('Agg')
        entries = []
        for path, recording_masks in zip(paths, aligned_masks):
            print(f'Loading {path}', flush=True)
            entries.append(load_recording(path, recording_masks, bands, args.moment))
        figures = plot_figures(entries, bands, roi_labels, args.moment, args.scale)
        output = args.output_dir or Path.cwd() / 'outputs' / 'spectrogram moments figures'
        for path in save_figures(figures, output):
            print(f'Saved {path}')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    import matplotlib.pyplot as plt
    if args.no_show:
        for figure in figures.values():
            plt.close(figure)
    else:
        plt.show()


if __name__ == '__main__':
    main()
