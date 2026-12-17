# How the main HoloDoppler pipeline works

This documents the `default` Laser Doppler Holography pipeline as implemented in
[`main_default.py`](../holodoppler/pipelines/main_default.py). It describes current
behavior, including surprising details; proposed improvements are listed separately.
The other registered pipelines (`lsci`, `pca_accumulation`,
`sliding_shack_hartmann`, `split_apertures`) are outside this walkthrough.

## Entry points and ownership

```bash
holodoppler preview path/to/recording.holo -c parameters/defaults/default.yaml
holodoppler process path/to/recording.holo -c parameters/defaults/default.yaml
```

To override the profile's backend for one run:

```bash
holodoppler process path/to/recording.holo -c parameters/defaults/default.yaml --backend numpy
```

The current profile uses these controls (excerpt, not a complete configuration):

```yaml
pipeline_name: default
backend: auto # auto, numpy, or cupy
save_averaged_spectrogram: true
directional_Doppler_image: true
```

There is no temporal-transform selector. The default pipeline always computes
the temporal FFT, and uses `moment0`, `moment0ff`, `moment1`, and `moment2`
throughout computation, registration, rendering, and saving.

The CLI loads YAML/JSON, applies overrides, and dispatches using `pipeline_name`.
The private `_prepare_input()` calls the shared `prepare_parameters()` to merge
the supplied settings over `parameters/defaults/default.yaml`, resolve recording
metadata, derive computation flags and validate the resulting configuration.
Reference and preview batch checks remain local to the default pipeline.
The lazy registry maps `default` to `main_default.process` and `preview_default`
to `main_default.preview`. The registry forwards callbacks only when the called
function accepts them.

| Code | Responsibility |
| --- | --- |
| [CLI](../holodoppler/cli/command.py), [registry](../holodoppler/pipelines/__init__.py) | Configuration loading and pipeline dispatch |
| [Configuration](../holodoppler/config/) | Resolve metadata placeholders and validate parameters |
| [File readers](../holodoppler/file_reader/file_reader.py) | Read `.holo` or `.cine` frame batches |
| [Default pipeline](../holodoppler/pipelines/main_default.py) | References, optical processing, outputs, finalization |
| [Batch runner](../holodoppler/core/processing.py) | Ordered CPU/GPU execution and progress |
| [Filtering](../holodoppler/core/filtering.py), [propagation](../holodoppler/core/propagation.py), [moments](../holodoppler/core/moments.py) | Numerical operations |
| [Saving](../holodoppler/saving/README.md) | Output selection, bounded saving jobs, media and numerical exports |

## Overall flow

```mermaid
flowchart TD
    A[Input recording and parameters] --> B[Resolve metadata and validate]
    B --> V[Validate registration and autofocus reference bounds]
    V --> C[Select complete batches]
    C --> D[Optional fixed Shack-Hartmann autofocus]
    D --> E[Optional registration reference]
    E --> F[Read next batch]
    F --> G[Optional spatial high-pass filter]
    G --> H[Optional per-batch wavefront estimate]
    H --> I[Spatial propagation with phase correction]
    I --> J[SVD clutter rejection]
    J --> K[Temporal FFT]
    K --> L[Power spectrum, moments and band maps]
    L --> M[Optional translation registration]
    M --> N{ECC enabled?}
    N -->|No| O[Resize scalar maps and render Doppler colors]
    O --> P[Stream outputs or retain in RAM]
    N -->|Yes| Q[Retain all batches in RAM]
    Q --> R[ECC registration after all batches]
    R --> S[Resize, render colors and save]
    P --> T[Save static diagnostics and close writers]
    S --> T
```

The temporal FFT always runs; it is part of the spectral pipeline, not a setting.

## 1. Setup and batch selection

The backend initially prefers CuPy if an actual CUDA operation succeeds;
otherwise it uses NumPy/SciPy. Each run selects `backend: auto`, `numpy`, or
`cupy`; the CLI can override it with `--backend`. Selecting `cupy` falls back
to NumPy if CUDA is unavailable.

The reader supplies file metadata. Values marked `use_holovibes` are resolved
from the `.holo` footer; supported `.cine` values marked `use_metadata` are
resolved from its header. Explicit numerical values remain unchanged. The
default pipeline passes its parameter mapping to resolvers that mutate it.
Validation happens once after resolution in shared preview/process setup. Enabled
registration and autofocus reference bounds are checked next, before processing
batch indices are calculated or output writers are opened. Preview retains its
first-batch behavior without translation registration or ECC. The registration
reference receives the fixed autofocus correction when autofocus is enabled.

[`calculate_batch_indices`](../holodoppler/core/batching.py) schedules only complete
batches. Let `N = batch_size`, `s = skip_every` (1 when omitted), and `b` be a
batch's starting source-frame index. The batch reads:

```text
b, b+s, b+2s, ..., b+(N-1)s
```

Starts advance by `batch_stride` source frames. `end_frame` is exclusive;
zero or a negative value means the end of the file. A batch fits when its last
selected frame is below that limit. Incomplete trailing batches are dropped.
If there are no complete batches, `process()` returns without producing outputs.

For example, `batch_size=256`, `skip_every=2`, `batch_stride=256` reads
`0,2,...,510`, then `256,258,...,766`: the batches overlap. Increasing
`skip_every` does not automatically increase the stride.

Batch arrays use `(N, H, W)`. The effective sampling frequency for frequency
calculations is `sampling_freq / s`, and FFT-bin spacing is that rate divided
by `N`. Batch cadence is instead `sampling_freq / batch_stride`.

## 2. Wavefront correction and registration references

### Symmetric propagation padding

For `Fresnel` and `AngularSpectrum`, set `zero_padding: [pad_y, pad_x]` to
add zeros to both sides of each spatial axis. For example, `[10, 20]` changes
`(H, W)` to `(H + 20, W + 40)`. Values must be nonnegative integers; either
axis may be zero. The default `false`, `null`, and `[0, 0]` disable padding.

CLI overrides also accept bracketed lists for any parameter:

```bash
holodoppler process path/to/recording.holo --set zero_padding=[10,10]
holodoppler preview path/to/recording.holo --set zero_padding='[10, 10]'
```

Lists may be nested and may include numbers, quoted strings, booleans, `null`,
and trailing commas. Quote the entire list when it contains spaces.

The Fresnel input kernel and any wavefront phase correction are applied before
padding. Output Fresnel and angular-spectrum kernels use the padded dimensions.
Propagation returns the full padded field, which feeds downstream processing;
existing output resizing settings still apply. Preview and registration references
use the same padding. Shack–Hartmann wavefront estimation remains unpadded.
`ScalableAngularSpectrum` retains its own fixed padding and rejects positive
`zero_padding` values.

### Fixed Shack-Hartmann autofocus

When enabled, `_get_autofocus_phase_term()` reads a reference starting at
`registration_ref_first_frame`, with `shack_hartmann_autofocus_batch_size`
selected frames (falling back to `batch_size`). This happens even if translation
registration is disabled. The reference receives the optional 2-D filter.

`_process_shack_hartmann()` constructs subaperture images using Fresnel or angular
spectrum propagation and estimates their displacements. It uses either the
graph-Laplacian or the alternative displacement method, then fits the selected
Zernike modes. The correction is `exp(-1j * phase)`.

Set `shack_hartmann_image: pca_sum` to construct each subaperture image from
PCA component magnitudes instead of the default `moment0` band power:

```yaml
shack_hartmann_image: pca_sum
shack_hartmann_pca_index_range: [0, 16]
```

The range is zero-based with an exclusive end, in ascending eigenvalue order,
matching `pca_sum`. PCA is computed independently on each propagated subaperture
over all supplied frames, with no DC removal. Selected component magnitudes are
summed without eigenvalue weighting. This bypasses Shack-Hartmann SVD filtering,
the temporal FFT, and frequency selection; `low_freq`, `high_freq`,
`shack_hartmann_svd_threshold`, and `shack_hartmann_svd_regularization` do not
affect these subimages. Main Doppler processing retains its own filtering.
The range end must fit every frame stack used for sensing, including autofocus
or separate registration references. This option works for Fresnel and angular
spectrum propagation, sequential and parallel subapertures, autofocus, and
sliding Shack-Hartmann accumulation. It is independent of `pca_compute`,
`pca_time_window`, and the full-image PCA range.

Autofocus rejects missing/nonfinite coefficients, absence of mode 4, excessive
absolute Z4, or a missing/nonfinite phase. Rejection logs a warning and continues
without correction; it does **not** fall back to per-batch Shack-Hartmann.
Coefficients and diagnostics can still be saved after rejection.

An accepted correction is reused for every batch. For Fresnel propagation,
`_fixed_fresnel_kernel()` combines it with the input kernel once before scheduling.
Matching autofocus and explicit registration references reuse the raw frame read.

### Translation reference

When `image_registration` is enabled, full processing uses the configured
`registration_ref_first_frame` and `registration_ref_batch_size`. If these match
the first processing batch, its `moment0ff` becomes the reference. Otherwise a separate
reference batch is processed through filtering, wavefront correction, propagation,
SVD, and the zeroth moment; unrelated outputs are skipped.

When autofocus is disabled and `shack_hartmann` is enabled, a fresh phase correction
is estimated per processing batch, and for a separately processed reference.

## 3. Processing one batch

`_process_one_batch()` wraps `_process_batch()` and translation registration.

Select `spatial_propagation: "ScalableAngularSpectrum"` for the bandlimited
three-FFT Scalable Angular Spectrum (SAS) method of
[Heintzmann, Loetgering and Wechsler (2023)](https://doi.org/10.1364/OPTICA.497809).
Set both `shack_hartmann: false` and `shack_hartmann_autofocus: false`;
the default presets enable autofocus, and SAS currently rejects both forms of
wavefront estimation. SAS is available in the default pipeline, previews, and
registration references, on NumPy and CuPy. Fresnel remains the default.

The core `scalable_angular_spectrum_transform()` uses orthonormal FFTs and returns
complex64 fields. By default it omits the final global and quadratic spatial
phase, which does not change temporal power spectra or intensity images.
Direct callers can set `use_output_kernel=True` to include these phase factors;
no radiometric amplitude factor is applied. The pipeline always omits them,
independently of `Fresnel_use_ouput_kernel`. The precompensation bandlimit can
cause vignetting at large propagation distances; SAS does not guarantee an
unvignetted field for arbitrary distances or input spectra.

1. **Optional spatial filtering:** `filter_2d()` applies a spatial FFT, removes
   a central elliptical low-frequency region, and transforms back.
2. **Optional live wavefront estimate:** used only when fixed autofocus is
   disabled and `shack_hartmann` is enabled.
3. **Spatial propagation:** Fresnel, angular spectrum, or scalable angular spectrum reconstructs complex
   holograms, applying the supplied phase correction when present.
4. **SVD clutter rejection:** holograms are cast to complex64. The implementation
   forms an `N × N` temporal covariance, eigendecomposes it, and projects away
   selected dominant modes. `number_of_values` removes the leading count;
   `amplitude_threshold` selects covariance eigenvalues above the threshold.
   `svd_remove_dc` subtracts the temporal mean first. A negative SVD threshold
   bypasses the entire filter, including mean removal. Pixel blocks limit
   intermediate work arrays, not total memory.
5. **Temporal FFT:** `fft(..., axis=0, norm="ortho")` always produces the complex
   spectrum. By default no temporal window is applied. With `welch_enabled: true`,
   complete segments of `welch_batch_size` selected frames (default 32) start every
   `welch_stride` selected frames (default 32); incomplete trailing segments are
   discarded. Both sizes must be positive integers; neither accepts null.
   `welch_windowing: null` applies no taper; a name such as `hann` or `hamming`
   selects a SciPy periodic taper. No additional detrending is performed.
6. **Power spectrum:** `P = abs(spectrum)**2`, optionally followed by corner
   compensation. Welch averages segment powers, normalized by the taper's mean
   squared weight when present, using one segment at a time. Frequency bins use
   the segment FFT length; all moments, Doppler maps and saved spectra use this
   averaged spectrum. Registration reference images use the same Welch settings
   and must contain at least one complete segment. Shack-Hartmann wavefront
   estimation is unchanged. Input `batch_size`, `batch_stride`, and output cadence
   remain unchanged; strides larger than the segment length leave gaps.
7. **Directional intermediates:** optional positive/negative maps are zeroth
   moments (sums of power) over directional PSD bins, with energy-preserving
   flat-field normalization. DC belongs to the nonnegative map only.
8. **Moments and bands:** reduce selected frequency bins into spatial maps.
9. **Flat-field correction:** `moment0ff = moment0 / gaussian_filter(moment0, sigma)`,
   returning zero wherever the blurred denominator is zero (also for extra ranges).
10. **Translation registration:** estimate `(shift_y, shift_x)` against reference
    `moment0ff` and apply it to the selected scalar maps, Doppler intermediates, and
    retained PSD. Save the shift as `registration`.

### Frequency bounds in YAML

All Hz bands include the lower cutoff and exclude the upper cutoff.
Moments, band power, negative spectral entropy and directional Doppler select
`low <= abs(f) < high`. Color Doppler uses `low <= f < high` on nonnegative bins.
Adjacent bands therefore count their shared boundary exactly once.

```yaml
low_freq: 0
high_freq: end
frequency_bands: [[0, 3000], [3000, nyquist]]
moments_frequency_ranges: [[0, end]]
color_Doppler_low_frequency_band: [0, 3000]
color_Doppler_high_frequency_band: [3000, nyquist]
directional_Doppler_frequency_band: [0, end]
```

- `nyquist` resolves to `sampling_freq / skip_every / 2` after metadata loading.
  The upper cutoff excludes the even-length FFT bin at negative Nyquist.
- `end` resolves to the next representable number above Nyquist. It includes
  that bin once, in the negative directional map. Odd-length FFTs have no
  Nyquist bin, so the two keywords select the same bins.
- Both keywords also work for `compute_gaussian_width_prefilter_max_freq`.
  A null directional band still inherits the main band. The fast pipeline's
  `frequency_ranges` use raw FFT indices and keep their own half-open convention.

Saved range names use resolved numeric cutoffs. Use output globs when
processing recordings with different sampling rates.

Frequencies retain their signs in the moment calculation:

```text
moment0(y,x) = sum P(f,y,x)
moment1(y,x) = sum f * P(f,y,x)
moment2(y,x) = sum f² * P(f,y,x)
```

These are raw discrete sums: there is no division by `moment0` or multiplication by
frequency-bin width. `moment1` can cancel between positive and negative frequencies;
it is not a mean speed. Interpreting these as physical flow quantities requires
additional calibration and conventions outside this function.

### Experimental twin-image suppression

Enable this option to estimate focused power from each batch's accumulated
`moment0`. The original moments and spectra remain available and unchanged.

```yaml
twin_image_removal: true
twin_image_iterations: 10
twin_image_strength: 1.0
twin_image_sigma: 30.0
```

The default `moment*` rules include the corrected image. For custom exports,
add these entries under `outputs` to compare images and their temporal means.

```yaml
outputs:
  moment0: [h5, avi]
  moment0_twin_removed: [h5, avi]
  moment0_time_projection: [png]
  moment0_twin_removed_time_projection: [png]
```

The model assumes incoherent addition of focused power and a co-located,
Gaussian-blurred copy. Strength is the relative power of the copy (zero
returns the input). Sigma is its standard deviation in reconstruction pixels
before registration or resizing. Estimate it from the spread of a narrow
feature at the current optical settings. The default 30 pixels is uncalibrated.
This approximation can suppress genuine broad structures, especially when
coherent interference remains. Check the original alongside the estimate.

Richardson–Lucy iteration starts from `moment0 / (1 + strength)` and uses two
reflected-boundary Gaussian filters per iteration. The correction precedes
registration and receives the same shifts and ECC transforms as the original.
Set `registration_image: moment0_twin_removed` to use it for the reference
and display-only preview. This also changes the image used to estimate shifts.

## 4. Outputs and finalization

| Saved name | Meaning / shape before saving |
| --- | --- |
| `moment0`, `moment1`, `moment2` | Canonical names throughout processing; one `(H,W)` map per batch |
| `moment0ff` | Gaussian flat-field-normalized `moment0` |
| `moment0ff_evm` | Optional final phase motion magnification of the completed `moment0ff` sequence |
| `spectrum_line` | Spatial mean of the full PSD; `(N,)` per batch |
| `band_k_low_high` | Mean PSD over the selected symmetric band; NaN if empty |
| `moment0_range_*`, `moment1_range_*`, `moment0ff_range_*` | Optional additional range moments and normalized power |
| `spectrograms` | Spatially resized, frequency-selected and frequency-binned PSD per batch |
| `averaged_spectrogram` | Full PSD averaged over the number of completed batches |
| `registration`, `registration_ecc` | Translation shifts and optional ECC transformations |
| `color_Doppler_image` | RGB composite from Gaussian-normalized low/high nonnegative-frequency power bands |
| `directional_Doppler_image` | HSV-derived RGB encoding of positive/negative spectrum maps |
| `directional_Doppler_m0_positive`, `directional_Doppler_m0_negative` | Separate grayscale M0+/M0− maps used by the directional composite |
| `shack_hartmann_*` | Optional wavefront, subaperture, coefficient and shift diagnostics |

With ECC disabled, `_finalize_spatial_result()` optionally resizes scalar maps
to `(max(H,W), max(H,W))`, then renders color/directional composites and removes
their internal intermediates. This stretches rectangular maps; it is not padding.
The default color mode decorrelation-stretches `[high, low, low]`; an alternative
uses Lab color with `moment0` lightness.
Each color band sums power from the FFT or Welch PSD.
Its Gaussian background uses `max(registration_flatfield_gw, 20)` with
replicate padding. Zero backgrounds produce zero.

ECC runs after all batches on the CPU, using the first computed `moment0ff` as
reference. It can follow translation registration if both are enabled. It warps
selected maps and Doppler intermediates, then finalizes each batch individually.
The full averaged PSD does not receive ECC correction.

### Execution and memory

Profiles group the workspace limits and subaperture execution mode under
`# backend management`:

```yaml
svd_block_size_mib: 8
registration_block_size_mib: 8
shack_hartmann_sub_aps_process: sequential # sequential or parallel
```

Both MiB settings accept a positive finite number or `null`. A numeric value
targets the size of an individual work array, not total RAM/VRAM consumption.
`svd_block_size_mib: null` processes all pixels in one block, including each
subaperture in sequential Shack-Hartmann processing.
`registration_block_size_mib: null` transforms the entire stack at once.
Omitting either setting keeps the 8 MiB default.

The subaperture mode is independent of these limits: `sequential` processes
subapertures one at a time; `parallel` uses batched SVD/FFTs and does not use the
SVD pixel-block limit. Choosing `null` removes workspace limiting; it does not
automatically change the execution mode or check available memory.

The shared `run_batches()` always delivers results in input order:

- **CPU:** 0 or 1 worker runs sequentially; larger counts use a bounded thread
  pool, capped at `max(1, cpu_count - 2)`. If needed, the first batch establishes
  a registration reference before parallel processing starts.
- **Synchronous GPU:** sequential batches, synchronized before consumption.
- **Asynchronous GPU:** one reader thread plus upload, compute, and download
  CUDA streams. Events enforce dependencies; compute remains ordered on a
  single stream. Pinned host buffers support transfers. `cupy_prefetch_depth`
  bounds all admitted batches, including pending reads. Consumption waits for
  the oldest result's download.

With `live_saving: true` and ECC disabled, results go straight to `DefaultOutput`.
With live saving disabled, temporal outputs are allocated after the first result
and retained for all batches. **ECC forces this buffering even with live saving
enabled.** On GPU, the full-PSD aggregate stays on device until finalization;
on CPU it is accumulated by the consumer. Both paths divide the accumulated PSD
by the number of completed batches once, before saving.
`averaged_spectrogram` is written to HDF5 only once at finalization; batch
updates modify the in-memory accumulator, never an HDF5 dataset.
The aggregate is exported only to HDF5; it produces no AVI, MP4, or PNG.
Streaming HDF5 datasets use one-batch chunks to avoid rewriting previous batches.
`h5compression` defaults to `0` (uncompressed); levels `1`–`9` enable gzip
for numerical HDF5 arrays, including the final averaged spectrogram, in both
live and buffered saving. Higher levels trade saving CPU time for smaller files.

For `B` completed batches, the saved aggregate is:

```text
averaged_spectrogram(f,y,x) = (1/B) * sum_b PSD_b(f,y,x)
```

Each batch contributes equally, including overlapping batches. Translation
registration is applied to each retained PSD before accumulation when enabled;
ECC is not applied to this aggregate. Frequency binning for the per-batch
`spectrograms` output does not change the full frequency axis of this average.

Saving workers are separate from processing workers. Their bounded queue applies
backpressure, propagates errors, and drains before writers close. Media averages
use unquantized values before final PNG generation. Numerical HDF5 exports follow
an explicit name policy; rendered Doppler images and extra range moments are
excluded. Coefficients and registration data also receive CSV exports.

The normal destination is `<input parent>/<stem>/<stem>_HD/`, with preview in
its `preview` subdirectory. Overwrite policy can change destination handling.
Video playback defaults to 30 FPS unless `output_fps` is explicitly supplied;
it is not automatically the acquisition-derived batch cadence.

### Preview differs from full processing

Preview reads one batch at `first_frame`, optionally computes fixed autofocus,
processes and finalizes that batch, saves a preview bundle, and returns the NumPy
`moment0ff` image. Full `process()` saves outputs and returns `None`.

Preview uses its own `moment0ff` as the translation reference, ignoring a separately
configured registration reference. It does not run ECC or the normal spectrogram
preparation/aggregation path; retained PSD is saved as `sh_psd`. It also does not
use the full run's precombined Fresnel kernel optimization. A preview therefore
does not exercise every behavior of a full run.

## Review: remaining design concerns

The changes above resolve the original sum/average mismatch, backend selection,
zero-denominator flat-field division, configurable temporal FFT, amplitude-based
directional power, and internal moment-name translation. Remaining observations
come from code review, not scientific validation against experimental recordings.

1. **Moments are raw sums.** Signed `moment1` cancellation, unnormalized `moment2`,
   and the distinction between band means and moment sums need to remain explicit
   in the output contract and metadata.
2. **There are two orchestration implementations.** `core/pipeline.py` provides
   setup, accumulation, ECC and saving for other pipelines. The default pipeline
   still owns its own orchestration for GPU aggregation and delayed color rendering.
   Default preview and process share local setup and validation helpers without
   importing `core.pipeline`.
3. **Output meaning is encoded in strings and dimensions.** Registration, resizing
   and saving independently infer semantics from keys and shapes. An output
   specification with axes, spatial/temporal role, registration policy and export
   formats would make additions safer. Generic saving shape inference can confuse
   a grayscale stack of width 3 or 4 with a color image.
4. **Preview and full processing offer different guarantees.** Preview does not
   verify explicit-reference alignment, ECC, or spectrogram binning. Shared setup
   and finalization with an explicit preview policy would reduce drift.
5. **Configuration is mutable and inconsistently defaulted.** Metadata resolution
   can change the caller's dictionary. Validation sometimes checks a default
   without inserting it, while processing later indexes the key directly. Build a
   complete resolved configuration once. Legacy spellings such as
   `Fresnel_use_ouput_kernel` and `save_spectograms` also remain.
6. **Memory and time behavior can surprise users.** ECC buffers all outputs even
   with live saving; video playback FPS is independent of acquisition cadence.
   Both should be visible before a run, with buffering estimates and distinct
   timing metadata.
7. **`_process_to_output()` has many responsibilities.** It owns reference setup,
   GPU aggregation, callbacks, ECC, and static/temporal saving. Explicit run state
   and finalization functions could clarify ownership and failure cleanup.

### Registration image and PCA flatfield

`registration_image` defaults to `moment0ff` and selects the computed scalar image
used for translation and ECC, including separately computed references. Examples
are `pca_sum`, `pca_sum_ff`, and `band_0_3000_6000`. Enable the corresponding
computation first; unavailable keys log a warning and fall back to `moment0ff`.
With `pca_compute: true`, setting `pca_flatfield: true` applies Gaussian flatfield
correction using `registration_flatfield_gw` and emits only `pca_sum_ff` instead
of `pca_sum`. Both PCA variants support numerical and media exports.

`pca_index_range` accepts integer bounds or effective rank expressions:

```yaml
pca_index_range: [0, 0.1*"effective rank"]
```

Each complete `pca_time_window` packet resolves its own bounds using entropy
effective rank `exp(-sum(p * log(p)))`, where `p` is the normalized nonnegative
PCA covariance eigenvalue spectrum. Expression bounds round up and are capped
at the packet size. Components retain ascending eigenvalue order and the upper
bound is exclusive, just as for integer slices. A zero-energy packet has rank
zero; equal resolved bounds produce a zero image, and reversed bounds raise an
error. Either bound may use an expression. To quote the entire expression in
YAML, use `[0, '0.1*"effective rank"']`.

The `pca_accumulation` pipeline always emits both `pca_sum` and `pca_sum_ff`.
Each output averages PCA magnitude sums from `accumulation` consecutive
`batch_size`-frame packets, using the `pca_range` component slice. Flatfield
correction is applied after averaging. Output starts advance by `batch_stride`
source frames, independently of accumulation; only full accumulation groups are
processed. With `skip_every`, packet sizes count sampled frames.
Live registration uses the first accumulated `pca_sum_ff` as a fixed reference
and shifts both accumulated outputs. Optional ECC runs on the completed
`pca_sum_ff` sequence and transforms both outputs before square resizing.
Preview returns the first accumulated `pca_sum_ff`. This pipeline does not run
Doppler moments, spectral filtering, or Shack-Hartmann correction.
Saved metadata retains the packet `batch_size` and `accumulation`, with
`output_frame_stride` equal to `batch_stride`. Unless explicitly configured,
video FPS is `sampling_freq / batch_stride` when sampling frequency is available.


Gaussian spectral width is enabled by `compute_gaussian_width: true`. The output
`gaussian_width` is intrinsic Gaussian FWHM in Hz, using the magnitude of the
post-SVD PSD in double precision (Welch when enabled), before corner compensation
and moment cutoffs. At least five FFT bins are required.
The estimator always uses every FFT bin of the complete spectrum.
For effective sampling frequency fs (accounting for frame skipping), define
Hk = sum abs(PSD(f)) exp(-i 2 pi k f/fs).
Then sigma = fs/(pi*sqrt(6)) * sqrt(log(abs(H1))-log(abs(H2))) and
FWHM = 2*sqrt(2*log(2))*sigma. No flat-field correction is applied.
An estimate is valid only for finite positive spectral sums, finite harmonic
magnitudes exceeding 100*double-epsilon*sum(abs(PSD)), and abs(H1)>abs(H2).
Invalid estimates return zero, matching the MATLAB implementation (despite its
comment promising NaN). Outputs are registered and saved alongside other scalar
maps, including numerical HDF5 data.

### Global and Local block SVD

The global SVD also provides `pc_sum_static` and `pc_sum_dynamic`: real images
summing absolute temporal PC coefficients over removed and retained components,
respectively. These use the input after optional temporal and spatial DC subtraction, before
local SVD or spectral processing. They sum amplitudes, rather than powers.
`svd_dc` is the 2D absolute temporal mean image removed by `svd_remove_dc`.
When `svd_remove_spatial_dc: true`, `svd_dc_spatial` is a separate 1D vector:
the absolute spatial mean of each frame after optional temporal-mean removal.
The spatial mean covers the entire image regardless of the SVD workspace block
size. Both DC outputs show amplitudes without eigenvalue weighting.
HDF5 and CSV store `svd_dc_spatial` as `(batches, frames_per_batch)`; its PNG
stacks batches as rows. It is omitted when spatial removal is disabled.
`svd_eigenvalues` contains descending, unnormalized covariance eigenvalues;
HDF5 and CSV use shape `(batches, temporal_components)`, with one batch per row.

The optional `eigen_spectrogram` output stores the power spectrum of every main
SVD temporal mode, including both removed and retained modes. Enable it with
`outputs: {eigen_spectrogram: [h5]}`. The canonical default enables this export.
Each batch provides
a real 2D `(mode, frequency)` array; HDF5 stacks these as `(batch, mode, frequency)`.
Rows follow the descending eigenvalues in `svd_eigenvalues`. Columns follow
`fftshift(fftfreq(batch_size, d=1/fs))`, where
`fs = sampling_freq / (skip_every or 1)` in Hz.

The computation is the squared magnitude of an orthonormal FFT of the conjugated
covariance eigenvectors, preserving the frequency sign of the reconstruction time
modes. Each row sums approximately to one, including zero-energy modes whose
eigenvectors are arbitrary. Values are linear power per bin, without eigenvalue
weighting, tapering, Welch averaging, or logarithmic scaling. The modes use the
main SVD's temporal/spatial DC preprocessing before rejection; a negative
`svd_threshold` uses uncentered input. Spatial registration, resizing, and the
`spectrogram_*` options do not modify this array.

The shipped default and offline profiles enable `svd_remove_nyquist_modes`.
This rejects entire main SVD modes concentrated near the Nyquist edge, in
addition to the existing SVD rejection. Set it to `false` to disable it;
configurations missing the option retain the previous behavior. A negative
`svd_threshold` bypasses both rejection mechanisms.
For each mode, the filter measures the power fraction weighted by
`exp(-0.5 * (d / svd_nyquist_width_bins)**2)`, where `d` is circular distance
from Nyquist in FFT bins. Neighbours wrap across both frequency-axis ends;
odd batch lengths use their actual half-bin distances from Nyquist.
The default width is `2.0` bins and modes scoring at least
`svd_nyquist_energy_fraction` (default `0.5`) are removed completely.
Static/dynamic PC summaries and reconstruction diagnostics use this combined
rejection selection. Eigenvalues and `eigen_spectrogram` retain all original
modes, including rejected modes, with unchanged ordering and normalization.
The internal reconstruction diagnostic `rejected_modes` identifies the columns
of `eigenvectors` associated with `removed_features`.

The default and offline profiles enable the PC, DC, and eigenvalue exports above.
Existing explicit `outputs`
configurations must select the new names, for example:

```yaml
outputs:
  pc_sum_static: [avi]
  pc_sum_static_time_projection: [png]
  pc_sum_dynamic: [avi]
  pc_sum_dynamic_time_projection: [png]
  svd_eigenvalues: [h5, csv, png]
  svd_dc: [avi]
  svd_dc_time_projection: [png]
  svd_dc_spatial: [h5, csv, png]
```

The `_time_projection` PNGs average the component-sum images across batches.
`svd_filter` defaults to `true`. Set `svd_filter: false` to bypass the main
SVD filter, including its temporal/spatial DC removal and Nyquist rejection,
without changing the threshold. Local block SVD and Gaussian-width SVD have
their own independent switches. A zero threshold remains a valid filter setting.
Negative `svd_threshold` also disables filtering for older parameter files.
When filtering is disabled, requested diagnostics use
uncentered input, with zero static projection and all components in dynamic.
`svd_dc` is zero when temporal removal is disabled or the threshold is negative.
`svd_dc_spatial` is omitted when the threshold is negative.

`svd_inverse_selection` defaults to `false`. Set it to `true` to keep the
eigenmodes the global filter would otherwise remove and remove their complement.
For example, `svd_threshold: 5` with `number_of_values` then keeps the five
largest modes and removes the lower modes. This applies to all selection modes,
including the combined Nyquist rejection. Temporal/spatial DC removal is unchanged,
and a negative threshold still bypasses filtering. Static/dynamic PC summaries and
diagnostics follow the actual removed/retained sets. Independent local,
Shack-Hartmann, and Gaussian-width SVD filters retain their own behavior.

Adaptive global SVD modes can replace `number_of_values`:

- `svd_filter_mode: effective_rank` removes
  `ceil(svd_effective_rank_multiplier * exp(-sum(p * log(p))))` components,
  capped at the temporal dimension. The multiplier defaults to `1.0` and must
  be finite and nonnegative.
- `svd_filter_mode: participation_ratio` removes
  `ceil(svd_participation_ratio_multiplier / sum(p**2))` leading components,
  capped at the temporal dimension. This rank equals `(sum(lambda)**2) / sum(lambda**2)`.
  The multiplier defaults to `1.0` and must be finite and nonnegative; zero removes no modes.
- `svd_filter_mode: energy_fraction` removes the smallest leading count reaching
  `svd_energy_fraction` of total covariance energy (default `0.9`, range `(0, 1]`).

Here `p` is the normalized nonnegative eigenvalue spectrum; zero entries do not
contribute to entropy. Numerical negative eigenvalues are clipped only for rank
selection; exported values remain raw. Zero-energy input removes zero modes.
All three modes ignore a nonnegative `svd_threshold`. The shared filter supports these
modes in other pipelines too; the new saved summaries belong to the default pipeline.

Set `svd_filter_by_bloc: true` to apply local SVD after global SVD in the default pipeline.
`svd_filter_by_bloc_window_size` is the square window side in pixels (default 5);
`svd_filter_by_bloc_window_stride` sets the window step along both spatial axes (default 1).
Increase it to run fewer local SVDs. It must be an integer between 1 and the
window size. Overlapping estimates are averaged, and final windows align with
the image edges so every pixel is covered. Windows must fit the image.
`svd_filter_by_bloc_threshold` counts leading singular components to remove
(default 0, disabling SVD). This count is independent of `svd_filter_mode`.
In both modes, `svd_remove_dc` subtracts each pixel's temporal mean before SVD,
including at threshold zero. The existing negative global threshold bypass remains unchanged.

Local block filtering uses spatial covariance `M?M` with `M` shaped
`(time, window_size?)`, removing the largest eigenvalue modes via projection.
`svd_filter_by_bloc_parallel: true` processes all windows in one batched solve.
The default `false` uses vectorized batches controlled by
`svd_filter_by_bloc_mib_block_size` (default 8 MiB; null processes all windows).
This is an estimated temporary-memory target, excluding input/output arrays
and eigensolver workspace; at least one window is processed per batch.
Parallel mode ignores this memory target and can require substantial RAM/VRAM.


## Explicit default output configuration

The optional `band_ratio` image divides the last configured `frequency_bands`
entry's mean PSD power by the first entry's mean PSD power, per pixel and batch.
Band order follows the list. Source bands are computed even if their exports
are disabled. Zero denominators, empty bands, and nonfinite values produce zero.
With one band, valid pixels are one; with no bands, the ratio is unavailable.

The optional `cumsum` image gives the first absolute frequency in Hz reaching
`cumsum_threshold` of each pixel's full PSD power (default `0.75`, valid range
`(0, 1]`). It folds positive and negative frequencies together, counts DC and
Nyquist once, and accumulates from zero frequency upward without interpolation.
It uses the PSD after main filtering, FFT or Welch, and optional corner
compensation; `low_freq` and `high_freq` do not limit this calculation. Frequency
values account for frame skipping and Welch segment length. Invalid or
zero-power spectra produce zero.

Both default presets export these images as AVI and MP4, with temporal-average
PNGs selected independently by `band_ratio_time_projection` and
`cumsum_time_projection`. Projections average per-batch ratios or threshold
frequencies after registration. Either image can also be a registration
reference. Exact rules override `band_*` wildcards; set both an image's formats
and its projection's formats to `[]` to disable it, unless registration needs it.
HDF5 can be requested through the same output rules.

The default profiles use `DefaultOutput` and an `outputs` mapping. For example:

```yaml
outputs:
  moment0: [h5, avi]
  moment0_time_projection: [h5, png]
  "band_*": [h5, mp4]
  "band_*_time_projection": [png]
  spectrum_line: [h5, csv, png]
  spectrograms: [h5]
  averaged_spectrogram: [h5]
```

Enable `moment0ff_evm: [avi, mp4]` under `outputs` to run the phase EVM
algorithm from `scripts/phase_evm.py` after all batches, ECC registration, and
spatial resizing. It uses gain 5 and a 0.5-3 Hz band at the video's `output_fps`
(30 by default; must exceed 6). Only the source `moment0ff` sequence is retained
for this step during live saving; it need not be exported separately. Fourier
workspaces use temporary disk files. A single-frame sequence is unchanged.
The canonical default enables this output; the other presets disable it.
Saved previews do not run temporal EVM.

To save M0+ and M0− as separate grayscale videos, add these entries to `outputs`:

```yaml
  directional_Doppler_m0_positive: [avi]
  directional_Doppler_m0_negative: [avi]
```

Either map can be selected independently, without exporting the combined
`directional_Doppler_image`. They use `directional_Doppler_frequency_band` and
the same energy-preserving flatfield normalization as the color composite,
after registration and resizing. Use `[h5, avi]` to retain numerical maps too,
or select their `_time_projection` outputs with `[png]` for average images.

Exact names override glob rules, including an empty list to disable a dataset.
Otherwise the last matching glob wins. Omitted datasets are not exported.
Format lists accept `h5`, `avi`, `mp4`, `csv`, and `png`; paths retain the usual
format subdirectories and shared HDF5 file. Invalid configuration fails before
processing. Unknown or unavailable exact output names warn at finalization.

Selecting an optional output enables its computation regardless of its legacy
compute/save flag. This includes Gaussian width, PCA, Doppler colors, live
Shack-Hartmann diagnostics, and spectra. Algorithm settings still configure the
computation: for example `pca_flatfield` determines whether PCA produces `pca_sum`
or `pca_sum_ff`. Autofocus and registration remain controlled by their processing
flags, and registration dependencies are retained even when not exported.

Every temporal output can have an independently selected `_time_projection`
dataset: an arithmetic mean over completed output batches, after registration,
resizing, and rendering. Projection-only selection does not save the source
stack. Streaming accumulates a running sum; buffered and ECC processing use the
same writer after correction. There are no implicit average PNGs. Cancellation
and writer failures do not finalize projections. `resize_averaged_images` applies
to projection PNGs. The existing full-spectrum temporal mean retains its name
`averaged_spectrogram`; no automatic renamed alias is generated. Explicitly
selecting `spectrograms_time_projection` averages the cropped/binned spectrograms,
which differ from the full-spectrum aggregate.

HDF5 accepts numerical datasets. AVI/MP4 accept temporal grayscale or RGB/RGBA
images; PNG accepts real-valued static vectors, tables, images, and image
projections. Any real-valued temporal vector also supports PNG: rows are completed
batches and columns are vector entries (for example, frequency bins for
`spectrum_line` or components for `svd_eigenvalues`). These grayscale images are
saved at finalization in both live and buffered modes; a single batch has shape
`(1, N)`. Vector time projections likewise become one-row images. CSV accepts scalar,
vector, and table datasets, including spectrum lines and registration traces;
spatial images and spectral cubes are not flattened into CSV. A spectral cube
cannot become a video merely because its last axis happens to have length 3 or 4.
Incompatible dataset/format pairs warn once with their name, shape, and reason,
while compatible exports continue. Actual encoder and filesystem failures raise.

Omitting `outputs` inherits all export rules in the canonical default YAML.
An explicit mapping replaces those rules, and `outputs: {}` disables all exports.
The same rules apply to saved previews and full processing. Display-only
previews compute only their registration reference.
