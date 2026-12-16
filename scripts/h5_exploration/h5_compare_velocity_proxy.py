"""Export retinal-artery signals and raw grayscale frequency-band images.

By default only the first configured recording is processed, into the project's
outputs/velocity_proxy directory. The second recording is on hold; pass
--both-recordings to resume comparison. --output-dir overrides the destination.
Signals include ROI means of M0, M2, M2/mean_xy(M0), and pixelwise v_proxy.
All masks still contribute to the union used for background inpainting.

Edit the startup settings below, or run (on one command line)::

    python scripts/h5_exploration/h5_compare_velocity_proxy.py a.cine b.holo
        --mask-set a_artery.png a_vein.png --mask-set b_artery.png b_vein.png
        --region-labels artery vein

Mask order must match the region labels in both sets. Any nonzero PNG pixel
selects a region; masks are resized with nearest-neighbor interpolation.
Recording paths resolve to <parent>/<stem>/<stem>_HD/h5/<unique H5>.
Direct .h5/.hdf5 inputs also work. When comparing both recordings, outputs
are placed in recording_1 and recording_2 under the output directory.

The estimator matches h5_estimate_velocity_proxy: sigma=sqrt(m2/mean_xy(m0)),
Telea background under the union of masks, then signed sqrt of the quadratic
difference, followed by a region mean. Units are Hz (no speed calibration).
F1 defaults to 6000 Hz; each recording uses F2=effective fs/2, with
effective fs=sampling_freq/skip_every from /HD_parameters. Saved spectrogram
bin centers and half-open absolute-frequency bands match the original script.
Incomplete saved spectrogram coverage raises an error rather than changing F2.

Band images are arithmetic means of both signed-frequency bins from the full
FFT-order /averaged_spectrogram (also accepts /averaged_sptrogram). Bands use
low <= abs(f) < high and exclude DC. Partially covered bands are clipped to
Nyquist and recorded in metadata; unavailable bands remain NaN. No PSD normalization is
applied. Images are native-size 16-bit grayscale PNGs without annotations,
axes or color bars, scaled linearly per band; scaling metadata is in JSON.
Bands without usable data are skipped. Unscaled band means remain in H5.
Time traces are saved as PNG (300 dpi), EPS and CSV, with a numerical H5
snapshot. Comparison figures are produced only with --both-recordings.
"""

import argparse
import csv
import json
from pathlib import Path

import h5py
import numpy as np
from PIL import Image
from tqdm.auto import tqdm

try:
    from scripts.h5_exploration.h5_estimate_velocity_proxy import (
        compute_results, save_results, resolve_h5, validate_bands,
        effective_sampling_frequency,
    )
except ModuleNotFoundError:
    from h5_estimate_velocity_proxy import (
        compute_results, save_results, resolve_h5, validate_bands,
        effective_sampling_frequency,
    )

try:
    from scripts.h5_exploration.h5_estimate_velocity_proxy import (
        frequency_axis, resized_mask, time_axis, roi_means, estimator_maps,
        inpaint_estimator, signed_quadratic_difference,
    )
except ModuleNotFoundError:
    from h5_estimate_velocity_proxy import (
        frequency_axis, resized_mask, time_axis, roi_means, estimator_maps,
        inpaint_estimator, signed_quadratic_difference,
    )


# Optional startup configuration for running without command-line arguments.
RECORDING_PATHS = [r"V:\261214_AUZ\261209_AUZ_OD_1.cine", r"V:\261214_AUZ\261209_AUZ_OD_Ruffier_1.cine"]  # The second path is held until --both-recordings.
MASK_SETS = [[r"V:\261214_AUZ\masks\mask_retinal_arteries.png",
r"V:\261214_AUZ\masks\mask_retinal_veins.png",
r"V:\261214_AUZ\masks\mask_choroidal_arteries.png"], [r"V:\261214_AUZ\masksRuffier\mask_retinal_arteries.png",
r"V:\261214_AUZ\masksRuffier\mask_retinal_veins.png",
r"V:\261214_AUZ\masksRuffier\mask_choroidal_arteries.png"]]  # PNG paths for recording 1 and recording 2, in label order.
REGION_LABELS = ['retinal_arteries', 'retinal_veins', 'choroidal_arteries']
RECORDING_LABELS = []  # Optional two display names; defaults to input stems.
F1_HZ = 6000
IMAGE_BANDS_HZ = [(1000, 2000), (2000, 3000), (3000, 4000), (4000, 5000),
                  (5000, 6000), (6000, 18500), (18500, 37000), (37000, 52000),
                  (52000, 58000), (58000, 75000)]
INPAINT_RADIUS = 2.0
FIRST_RECORDING_ONLY = True  # Preserve the second recording's settings for later.
OUTPUT_DIR = Path(__file__).resolve().parents[2] / 'outputs' / 'velocity_proxy'
TRACE_REGION = 'retinal_arteries'
# Okabe-Ito palette, with line styles providing a second visual cue.
REGION_COLORS = ('#0072B2', '#D55E00', '#009E73', '#CC79A7', '#E69F00',
                 '#56B4E9', '#000000')
LINE_STYLES = ('-', '--', '-.', ':')
PLOT_STYLE = {
    'font.family': 'DejaVu Sans', 'font.size': 10, 'axes.titlesize': 11,
    'axes.labelsize': 10, 'axes.spines.top': False, 'axes.spines.right': False,
    'axes.linewidth': 0.8, 'xtick.direction': 'out', 'ytick.direction': 'out',
    'legend.fontsize': 9, 'legend.framealpha': 1.0, 'legend.edgecolor': 'white',
    'lines.linewidth': 1.4, 'savefig.facecolor': 'white',
    'pdf.fonttype': 42, 'ps.fonttype': 42,
}


def mean_band_images(path, bands):
    """Stream full FFT planes once, retaining finite per-pixel band means."""
    validate_bands(bands)
    with h5py.File(path, 'r') as handle:
        parameters = json.loads(handle['HD_parameters'][()])
        fs, _ = effective_sampling_frequency(parameters)
        name = ('averaged_spectrogram' if 'averaged_spectrogram' in handle
                else 'averaged_sptrogram')
        if name not in handle:
            raise ValueError('H5 must contain /averaged_spectrogram.')
        data = handle[name]
        if data.ndim != 3 or any(size == 0 for size in data.shape):
            raise ValueError(f'/{name} must have nonempty shape (NF, NY, NX).')
        if not np.issubdtype(data.dtype, np.number) or np.iscomplexobj(data):
            raise ValueError(f'/{name} must contain real power values.')
        frequency = np.abs(np.fft.fftfreq(data.shape[0], d=1 / fs))
        covered = np.asarray([(low, min(high, fs / 2)) for low, high in bands])
        selected = np.asarray([(frequency >= low) & (frequency < high) & (frequency > 0)
                               for low, high in covered])
        totals = np.zeros((len(bands), *data.shape[1:]), dtype=float)
        counts = np.zeros_like(totals, dtype=np.int64)
        for index in np.flatnonzero(selected.any(axis=0)):
            plane = np.asarray(data[index], dtype=float)
            finite = np.isfinite(plane)
            targets = selected[:, index]
            totals[targets] += np.where(finite, plane, 0)
            counts[targets] += finite
        images = np.full_like(totals, np.nan)
        np.divide(totals, counts, out=images, where=counts > 0)
    return dict(dataset=name, requested_bands_hz=np.asarray(bands),
                covered_bands_hz=covered, selected_bins=selected.sum(axis=1),
                images=images, fs_eff=fs)


def output_directory(recording):
    source = Path(recording).expanduser().resolve()
    if source.suffix.lower() in ('.h5', '.hdf5'):
        return source.parent / f'{source.stem}_velocity_proxy'
    return source.parent / source.stem / 'velocity_proxy'


def analyze(recording, masks, labels, f1, bands, radius, progress=True):
    path = resolve_h5(recording)
    with h5py.File(path, 'r') as handle:
        fs, _ = effective_sampling_frequency(json.loads(handle['HD_parameters'][()]))
    if not np.isfinite(f1) or not 0 < f1 < fs / 2:
        raise ValueError(f'{path}: F1 must be positive and below Nyquist ({fs / 2:g} Hz).')
    # Validate/read the small static aggregate before the expensive time series.
    images = mean_band_images(path, bands)
    colors = [REGION_COLORS[i % len(REGION_COLORS)] for i in range(len(labels))]
    result = compute_region_results(path, masks, labels, colors, [(f1, fs / 2)], radius, progress)
    result['band_images'] = images
    return result


def compute_region_results(path, mask_paths, labels, colors, bands, radius, progress):
    """Compute all requested traces in one streaming pass through /spectrograms."""
    names = ('moment_0', 'moment_2', 'm2_over_mean_m0_xy', 'sigma_proxy',
             'sigma_background', 'velocity_proxy')
    with h5py.File(path, 'r') as handle:
        parameters = json.loads(handle['HD_parameters'][()])
        data = handle['spectrograms']
        if data.ndim != 4 or any(size == 0 for size in data.shape):
            raise ValueError('/spectrograms must be nonempty (NT, NF, NY, NX).')
        if not np.issubdtype(data.dtype, np.number) or np.iscomplexobj(data):
            raise ValueError('/spectrograms must contain real power values.')
        nt, nf, ny, nx = data.shape
        frequencies, selections, fs, resolution = frequency_axis(parameters, nf, bands)
        masks = np.asarray([resized_mask(p, (ny, nx)) for p in mask_paths])
        union = masks.any(axis=0)
        traces = {name: np.full((len(bands), len(masks), nt), np.nan) for name in names}
        global_m0 = np.full((len(bands), nt), np.nan)
        print(f'Spectrograms: {data.shape}; band {bands}; resolution {resolution:g} Hz', flush=True)
        for t in tqdm(range(nt), desc='Region traces', unit='frame', disable=not progress):
            spectrum = np.asarray(data[t], dtype=np.float64)
            for b, selected in enumerate(selections):
                power = spectrum[selected]
                m0 = power.sum(axis=0, dtype=np.float64)
                m2 = np.einsum('f,fyx->yx', frequencies[selected] ** 2, power)
                denominator = m0.mean()
                global_m0[b, t] = denominator
                normalized = m2 / denominator if np.isfinite(denominator) and denominator > 0 else np.full_like(m2, np.nan)
                sigma = estimator_maps({0: m0, 2: m2}, {'sigma_proxy'})['sigma_proxy']
                background = inpaint_estimator(sigma, union, radius)
                maps = dict(moment_0=m0, moment_2=m2, m2_over_mean_m0_xy=normalized,
                            sigma_proxy=sigma, sigma_background=background,
                            velocity_proxy=signed_quadratic_difference(sigma, background))
                for name, image in maps.items():
                    traces[name][b, :, t] = roi_means(image, masks)
        time, timed = time_axis(parameters, nt)
    return dict(source=str(path), parameters=parameters, bands=np.asarray(bands),
                roi_labels=list(labels), roi_colors=colors, masks=masks,
                mask_paths=[str(p) for p in mask_paths], inpaint_radius=radius,
                frequencies_hz=frequencies, selections=selections, fs_eff=fs,
                frequency_resolution_hz=resolution, time=time, timed=timed,
                traces=traces, mean_maps={}, full_field_mean_m0=global_m0)


def export_tables(result, directory):
    values = result['traces']['velocity_proxy'][0]
    with (directory / 'velocity_proxy_traces.csv').open('w', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        writer.writerow(['time_s' if result['timed'] else 'frame', *result['roi_labels']])
        writer.writerows(zip(result['time'], *values))
    with (directory / 'velocity_proxy_summary.csv').open('w', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        writer.writerow(['region', 'f1_hz', 'f2_hz', 'finite_frames', 'mean_hz', 'std_hz'])
        for label, trace in zip(result['roi_labels'], values):
            finite = trace[np.isfinite(trace)]
            writer.writerow([label, *result['bands'][0], len(finite),
                             finite.mean() if finite.size else np.nan,
                             finite.std() if finite.size else np.nan])
    for r, region in enumerate(result['roi_labels']):
        if region != TRACE_REGION:
            continue
        with (directory / f'{region}_signals.csv').open('w', newline='', encoding='utf-8') as file:
            writer = csv.writer(file)
            writer.writerow(['time_s' if result['timed'] else 'frame', 'M0', 'M2',
                             'M2_over_mean_M0_xy_hz2', 'v_proxy_hz', 'mean_M0_xy'])
            writer.writerows(zip(result['time'],
                *[result['traces'][key][0, r] for key in
                  ('moment_0', 'moment_2', 'm2_over_mean_m0_xy', 'velocity_proxy')],
                result['full_field_mean_m0'][0]))


def save_figure(figure, directory, name):
    for extension in ('png', 'eps'):
        figure.savefig(directory / f'{name}.{extension}', dpi=300, bbox_inches='tight')


def band_title(images, index):
    low, high = images['requested_bands_hz'][index] / 1000
    title = f'{low:g}-{high:g} kHz'
    if not images['selected_bins'][index]:
        return title + '\nNo frequency bins available'
    covered_high = images['covered_bands_hz'][index, 1] / 1000
    if covered_high < high:
        title += f'\nClipped at Nyquist: {covered_high:g} kHz'
    return title


def plot_recording(result, label, directory):
    import matplotlib.pyplot as plt

    with plt.rc_context(PLOT_STYLE):
        figure, ax = plt.subplots(figsize=(7.2, 3.6), layout='constrained')
        try:
            for index, (region, color, values) in enumerate(zip(
                    result['roi_labels'], result['roi_colors'], result['traces']['velocity_proxy'][0])):
                ax.plot(result['time'], values / 1000, color=color,
                        linestyle=LINE_STYLES[index % len(LINE_STYLES)], label=region)
            f1, f2 = result['bands'][0] / 1000
            ax.set(title=f'{label}: {f1:g}-{f2:g} kHz',
                   xlabel='Elapsed time (s)' if result['timed'] else 'Frame',
                   ylabel='Velocity proxy (kHz)')
            ax.legend()
            save_figure(figure, directory, 'velocity_proxy_regions')
        finally:
            plt.close(figure)
        if TRACE_REGION in result['roi_labels']:
            r = result['roi_labels'].index(TRACE_REGION)
            signals = [('moment_0', 'M0 (saved power units)'),
                       ('moment_2', 'M2 (saved power units Hz²)'),
                       ('m2_over_mean_m0_xy', 'M2 / mean_xy(M0) (Hz²)'),
                       ('velocity_proxy', 'Velocity proxy (Hz)')]
            figure, axes = plt.subplots(4, 1, figsize=(8, 9), sharex=True, layout='constrained')
            try:
                for index, (ax, (key, ylabel)) in enumerate(zip(axes, signals)):
                    ax.plot(result['time'], result['traces'][key][0, r], color=REGION_COLORS[index])
                    ax.set_ylabel(ylabel)
                    ax.ticklabel_format(axis='y', style='sci', scilimits=(-3, 4), useMathText=True)
                axes[-1].set_xlabel('Elapsed time (s)' if result['timed'] else 'Frame')
                figure.suptitle(f'{label}: {TRACE_REGION}\n{f1:g}-{f2:g} kHz')
                save_figure(figure, directory, f'{TRACE_REGION}_signals')
            finally:
                plt.close(figure)
            for index, (key, ylabel) in enumerate(signals):
                figure, ax = plt.subplots(figsize=(7.2, 3.6), layout='constrained')
                try:
                    ax.plot(result['time'], result['traces'][key][0, r], color=REGION_COLORS[index])
                    ax.set(title=TRACE_REGION, ylabel=ylabel,
                           xlabel='Elapsed time (s)' if result['timed'] else 'Frame')
                    save_figure(figure, directory, f'{TRACE_REGION}_{key}')
                finally:
                    plt.close(figure)
        export_raw_images(result['band_images'], directory)
        export_mask_diagnostics(result, directory)


def export_mask_diagnostics(result, directory):
    """Overlay the actual calculation mask and its outside neighborhood.

    Recombine contiguous band means with frequency-bin weights to obtain the
    6 kHz-Nyquist mean, without reading the recording again. Neighbor pixels
    are defined on the spectrogram grid before resizing for display.
    """
    import matplotlib.pyplot as plt
    from scipy.ndimage import binary_dilation

    if TRACE_REGION not in result['roi_labels']:
        return
    bands = result['band_images']
    low, high = result['bands'][0]
    intervals = bands['covered_bands_hz']
    selected = np.flatnonzero((intervals[:, 0] >= low) & (intervals[:, 1] <= high)
                              & (intervals[:, 1] > intervals[:, 0]))
    selected = selected[np.argsort(intervals[selected, 0])]
    if (not len(selected) or intervals[selected[0], 0] != low
            or intervals[selected[-1], 1] != high
            or np.any(intervals[selected[:-1], 1] != intervals[selected[1:], 0])):
        return
    weights = bands['selected_bins'][selected]
    images = bands['images'][selected]
    valid = np.isfinite(images)
    total = np.sum(np.where(valid, images, 0) * weights[:, None, None], axis=0)
    count = np.sum(valid * weights[:, None, None], axis=0)
    mean = np.full(total.shape, np.nan)
    np.divide(total, count, out=mean, where=count > 0)
    mask = result['masks'][result['roi_labels'].index(TRACE_REGION)]
    union = np.any(result['masks'], axis=0)
    radius = max(1, int(np.ceil(result['inpaint_radius'])))
    yy, xx = np.mgrid[-radius:radius + 1, -radius:radius + 1]
    neighbors = binary_dilation(mask, structure=xx ** 2 + yy ** 2 <= radius ** 2) & ~union

    def display_mask(value):
        return np.asarray(Image.fromarray(value).resize(
            (mean.shape[1], mean.shape[0]), Image.Resampling.NEAREST), dtype=bool)

    display_roi, display_neighbors = display_mask(mask), display_mask(neighbors)
    with plt.rc_context(PLOT_STYLE):
        for with_neighbors in (False, True):
            figure, ax = plt.subplots(figsize=(7, 7), layout='constrained')
            try:
                ax.imshow(mean, cmap='gray', origin='upper', interpolation='nearest')
                overlay = np.zeros((*mean.shape, 4))
                overlay[display_roi] = (0, .7, 1, .4)
                if with_neighbors:
                    overlay[display_neighbors] = (1, .55, 0, .7)
                ax.imshow(overlay, interpolation='nearest')
                if display_roi.any() and not display_roi.all():
                    ax.contour(display_roi, levels=[.5], colors=['#56B4E9'], linewidths=.6)
                ax.set_axis_off()
                title = f'{TRACE_REGION}: {low / 1000:g}-{high / 1000:g} kHz'
                if with_neighbors:
                    title += f'\nCyan: mask; orange: outside neighbors ({radius} spectrogram pixels)'
                ax.set_title(title)
                suffix = 'mask_neighbors' if with_neighbors else 'mask_overlay'
                figure.savefig(directory / f'{TRACE_REGION}_{suffix}_6000_75000_hz.png',
                               dpi=200, bbox_inches='tight', facecolor='white')
            finally:
                plt.close(figure)


def export_raw_images(images, directory):
    """Write native-size grayscale PNGs without axes, borders or color bars.

    PNG cannot store floating power: finite values are linearly mapped from
    each band's min/max to 16-bit grayscale. Unscaled arrays remain in H5.
    Unavailable bands are skipped and recorded in the accompanying JSON.
    """
    metadata = []
    for index, image in enumerate(images['images']):
        low, high = images['requested_bands_hz'][index]
        finite = np.isfinite(image)
        entry = dict(low_hz=float(low), high_hz=float(high),
                     covered_high_hz=float(images['covered_bands_hz'][index, 1]),
                     selected_bins=int(images['selected_bins'][index]))
        if finite.any():
            minimum, maximum = float(image[finite].min()), float(image[finite].max())
            scaled = np.zeros_like(image)
            if maximum > minimum:
                scaled[finite] = (image[finite] - minimum) / (maximum - minimum)
            filename = f'mean_image_{low:g}_{high:g}_hz.png'
            Image.fromarray(np.round(scaled * 65535).astype(np.uint16)).save(directory / filename)
            entry.update(filename=filename, minimum=minimum, maximum=maximum)
        else:
            entry['status'] = 'No frequency bins or finite pixels available'
        metadata.append(entry)


def plot_comparison(results, names, directories):
    import matplotlib.pyplot as plt

    with plt.rc_context(PLOT_STYLE):
        for index, region in enumerate(results[0]['roi_labels']):
            figure, axes = plt.subplots(2, 1, figsize=(7.2, 5.2), sharey=True, layout='constrained')
            try:
                for recording_index, (ax, result, name) in enumerate(zip(axes, results, names)):
                    f1, f2 = result['bands'][0] / 1000
                    ax.plot(result['time'], result['traces']['velocity_proxy'][0, index] / 1000,
                            color=result['roi_colors'][index], linestyle=LINE_STYLES[recording_index])
                    ax.set(title=f'{name}: {f1:g}-{f2:g} kHz', ylabel='Velocity proxy (kHz)',
                           xlabel='Elapsed time (s)' if result['timed'] else 'Frame')
                figure.suptitle(region)
                for directory in directories:
                    save_figure(figure, directory, f'comparison_region_{index + 1:02d}')
            finally:
                plt.close(figure)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('recordings', nargs='*', type=Path, default=RECORDING_PATHS)
    parser.add_argument('--mask-set', action='append', nargs='+', type=Path,
                        help='One set per recording; masks follow region-label order.')
    parser.add_argument('--region-labels', nargs='+', default=REGION_LABELS)
    parser.add_argument('--recording-labels', nargs='+', default=RECORDING_LABELS)
    parser.add_argument('--both-recordings', action='store_true', help='Resume the second recording.')
    parser.add_argument('--f1', type=float, default=F1_HZ)
    parser.add_argument('--image-band', action='append', nargs=2, type=float, metavar=('LOW', 'HIGH'))
    parser.add_argument('--inpaint-radius', type=float, default=INPAINT_RADIUS)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--no-progress', action='store_true')
    args = parser.parse_args(argv)
    masks = args.mask_set if args.mask_set is not None else MASK_SETS
    if FIRST_RECORDING_ONLY and not args.both_recordings:
        args.recordings = args.recordings[:1]
        masks = masks[:1]
    if not 1 <= len(args.recordings) <= 2 or len(masks) != len(args.recordings):
        parser.error('Supply one or two recordings and one mask set per recording.')
    labels = args.region_labels
    if (not labels or any(not label.strip() for label in labels)
            or len(set(labels)) != len(labels) or any(len(m) != len(labels) for m in masks)):
        parser.error('Supply unique nonempty region labels and one mask per label in each set.')
    bands = args.image_band if args.image_band is not None else IMAGE_BANDS_HZ
    validate_bands(bands)
    names = (args.recording_labels or [Path(path).stem for path in args.recordings])[:len(args.recordings)]
    if len(names) != len(args.recordings):
        parser.error('Supply one display label per active recording.')
    root = args.output_dir or OUTPUT_DIR
    directories = [(root / f'recording_{i + 1}' if len(args.recordings) > 1 else root)
                   for i, path in enumerate(args.recordings)]
    if len(directories) > 1 and directories[0].resolve() == directories[1].resolve():
        parser.error('Output directories coincide; use --output-dir to separate the recordings.')
    results = []
    for path, mask_set, name, directory in zip(args.recordings, masks, names, directories):
        print(f'Analyzing {name}: {path}', flush=True)
        result = analyze(path, mask_set, labels, args.f1, bands, args.inpaint_radius, not args.no_progress)
        result['recording_label'] = name
        directory.mkdir(parents=True, exist_ok=True)
        save_results(directory / 'velocity_proxy_results.h5', result)
        plot_recording(result, name, directory)
        results.append(result)
        print(f'Saved results to {directory}', flush=True)
    if len(results) > 1:
        plot_comparison(results, names, directories)


if __name__ == '__main__':
    main()
