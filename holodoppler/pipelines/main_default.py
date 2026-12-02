import numpy as np

from holodoppler import backend
from holodoppler.config import (
    update_from_cine_metadata,
    update_from_holo_footer,
    validate_main_parameters,
)
from holodoppler.core.batching import calculate_batch_indices
from holodoppler.core.doppler_images import composite_band, directional, finish_doppler_images
from holodoppler.core.filtering import (
    pca_packet_mean,
    corner_compensation,
    filter_2d,
    fourier_time_transform,
    frequency_symmetric_filtering,
    symmetric_frequency_slices,
    svd_filter,
    svd_filter_by_bloc,
    welch_power_spectrum,
    butterworth_high_pass_filter
)
from holodoppler.core.image_utils import (
    gaussian_flatfield,
    resize_frames,
)
from holodoppler.core.moments import moments, gaussian_width, neg_spectral_entropy, cumsum_frequency
from holodoppler.core.plots import plot_phase_with_slopes_rgb
from holodoppler.core.processing import run_batches
from holodoppler.core.progress import check_cancelled
from holodoppler.core.propagation import (
    scalable_angular_spectrum_transform,
    angular_spectrum_transform,
    angular_spectrum_transform_with_phase,
    build_fresnel_kernel_in,
    fresnel_transform,
    fresnel_transform_with_phase,
)
from holodoppler.core.registration import (
    apply_ecc_registration,
    apply_register_images_shifts,
    register_images_shifts,
    register_with_ecc,
)
from holodoppler.core.shack_hartmann import (
    calculate_displacements,
    calculate_displacements_graph_laplacian,
    construct_subapertures_angular,
    construct_subapertures_fresnel,
)
from holodoppler.core.zernike import (
    fit_zernike_angular_spectrum,
    fit_zernike_fresnel,
)
from holodoppler.file_reader import FileReader
from holodoppler.saving.default_output import needed as _output_needed
from holodoppler.logging import logger
from holodoppler.saving import (
    OutputClass,
    DefaultOutput,
    save_outputs,
)


def _frame_stack(frames):
    return frames[None, ...] if frames.ndim == 2 else frames


def _validate_reference_batch(reader, first, size, label, skip_every=None):
    step = 1 if skip_every is None else skip_every
    if size <= 0 or first < 0 or first + (size - 1) * step >= reader.total_frames:
        raise ValueError(
            f"{label} batch (first_frame={first}, batch_size={size}) "
            f"cannot fit within {reader.total_frames} file frames"
        )


def _reference_batch(parameters):
    if parameters.get("image_registration", False):
        return parameters["registration_ref_first_frame"], parameters["registration_ref_batch_size"]
    return parameters["first_frame"], parameters["batch_size"]


def _prepare_input(file_path, parameters, *, preview=False, preview_reference=False):
    from holodoppler.saving.default_output import computation_parameters
    parameters = computation_parameters(parameters)
    backend.set_backend(parameters.get("backend", "auto"))
    reader = FileReader(file_path)
    if reader.extension == ".holo":
        parameters = update_from_holo_footer(parameters, reader.footer)
    elif reader.extension == ".cine":
        parameters = update_from_cine_metadata(parameters, reader.header)
    validate_main_parameters(parameters)
    skip = parameters.get("skip_every")
    if parameters.get("image_registration", False):
        _validate_reference_batch(reader, parameters["registration_ref_first_frame"],
                                  parameters["registration_ref_batch_size"],
                                  "Registration reference", skip)
    if parameters.get("shack_hartmann_autofocus", False):
        _validate_reference_batch(reader, parameters["registration_ref_first_frame"],
                                  parameters.get("shack_hartmann_autofocus_batch_size",
                                                 parameters["batch_size"]),
                                  "Autofocus reference", skip)
    if preview:
        first, size = (_reference_batch(parameters) if preview_reference else
                       (parameters["first_frame"], parameters["batch_size"]))
        _validate_reference_batch(reader, first, size, "Preview", skip)
        indices = range(first, first + 1)
    else:
        indices = calculate_batch_indices(
            parameters["first_frame"], parameters.get("end_frame", 0),
            parameters["batch_size"], parameters["batch_stride"], reader.total_frames,
            skip_every=skip,
        )
    return reader, parameters, indices



def _registration_image(result, parameters, *, stacked=False):
    key = parameters.get("registration_image", "moment0ff")
    if getattr(result.get(key), "ndim", None) not in ((2, 3) if stacked else (2,)):
        logger.warning("Registration image %r unavailable; using moment0ff", key)
        key = "moment0ff"
    return result[key]


def _reference_output_key(parameters, result):
    """Resolve against outputs that a normal, unregistered batch can produce."""
    key = parameters.get("registration_image", "moment0ff")
    if getattr(result.get(key), "ndim", None) == 2:
        return key
    available = {"moment0", "moment0ff", "moment1", "moment2", "neg_spectral_entropy"}
    available.add("cumsum")
    if parameters.get("frequency_bands"):
        available.add("band_ratio")
    available.update({"pc_sum_static", "pc_sum_dynamic", "svd_dc"})
    if parameters.get("compute_gaussian_width", True):
        available.add("gaussian_width")
    if parameters.get("pca_compute", False):
        available.add("pca_sum_ff" if parameters.get("pca_flatfield", False) else "pca_sum")
    if parameters.get("directional_Doppler_image", False):
        available.update({"_directional_Doppler_pos", "_directional_Doppler_neg"})
    if parameters.get("color_Doppler_image", False):
        available.update({"_color_Doppler_low", "_color_Doppler_high"})
    for index, (low, high) in enumerate(parameters.get("frequency_bands", [])):
        available.add(f"band_{index}_{low}_{high}")
    for index, (low, high) in enumerate(parameters.get("moments_frequency_ranges") or ()):
        available.update(f"{name}_range_{index}_{low}_{high}"
                         for name in ("moment0", "moment1", "moment2", "moment0ff"))
    return key if key in available else "moment0ff"


def _reference_from_psd(parameters, psd, target):
    """Compute just the selected image, retaining normal-batch precision."""
    xp = backend.xp
    fs = parameters["sampling_freq"] / (parameters.get("skip_every") or 1)

    if target == "cumsum":
        return {target: cumsum_frequency(xp, psd, fs, parameters.get("cumsum_threshold", 0.75))}
    if target == "band_ratio":
        bands = parameters["frequency_bands"]
        first = _mean_band(psd, fs, *bands[0])
        last = first if len(bands) == 1 else _mean_band(psd, fs, *bands[-1])
        return {target: _band_ratio(first, last)}

    def selected_moment(low, high, order):
        indices, frequencies = frequency_symmetric_filtering(
            xp, backend.fft, psd.shape[0], fs, low, high)
        return moments(xp, psd[indices], frequencies, [order])[0]

    def flatfield(image):
        return gaussian_flatfield(image, parameters.get("registration_flatfield_gw", 1.0),
                                  backend.gaussian_filter)

    if target in {"moment0", "moment0ff", "moment1", "moment2"}:
        order = 0 if target == "moment0ff" else int(target[-1])
        image = selected_moment(parameters["low_freq"], parameters.get("high_freq"), order)
        return ({"moment0": image, "moment0ff": flatfield(image)}
                if target == "moment0ff" else {target: image})
    if target.startswith("_directional_Doppler_"):
        band = parameters.get("directional_Doppler_frequency_band") or (
            parameters["low_freq"], parameters.get("high_freq"))
        positive, negative = directional(xp, backend.gaussian_filter, psd, *band, fs,
                                        parameters.get("directional_Doppler_gaussian_width", 35.))
        return {target: positive if target.endswith("pos") else negative}
    if target.startswith("_color_Doppler_"):
        name = target.rsplit("_", 1)[1]
        band = parameters.get(f"color_Doppler_{name}_frequency_band",
                              [3000, 9000] if name == "low" else [9000, 18000])
        return {target: composite_band(
            xp, backend.gaussian_filter, psd, *band, fs,
            parameters.get("registration_flatfield_gw", 1.0))}
    for index, (low, high) in enumerate(parameters.get("frequency_bands", [])):
        if target == f"band_{index}_{low}_{high}":
            slices = symmetric_frequency_slices(psd.shape[0], fs, low, high)
            count = sum(part.stop - part.start for part in slices)
            image = _band_moments(psd, fs, low, high, [0])[0]
            return {target: image / count if count else xp.full_like(image, xp.nan)}
    for index, (low, high) in enumerate(parameters.get("moments_frequency_ranges") or ()):
        if target.endswith(f"_range_{index}_{low}_{high}"):
            order = int(target[6]) if target.startswith(("moment1_", "moment2_")) else 0
            image = selected_moment(low, high, order)
            return {target: flatfield(image) if target.startswith("moment0ff_") else image}
    raise ValueError(f"Unsupported registration image: {target}")


def _process_batch(parameters, frames, phase_term=None, output_dict=None,
                   reference_only=False, propagation_kernel=None):
    xp = backend.xp
    fft = backend.fft

    if output_dict is None:
        output_dict = {}
    target = _reference_output_key(parameters, output_dict) if reference_only else None
    if reference_only and target in output_dict:
        return output_dict

    prop_method = parameters["spatial_propagation"]

    # ------------------------------------------------------------
    # Spatial propagation
    # ------------------------------------------------------------
    if prop_method == "ScalableAngularSpectrum":
        if phase_term is not None or propagation_kernel is not None:
            raise ValueError("ScalableAngularSpectrum does not support wavefront correction")
        holograms = scalable_angular_spectrum_transform(
            xp, fft, frames, parameters["z"], parameters["pixel_pitch"],
            parameters["wavelength"],
        )
    elif propagation_kernel is not None:
        holograms = fresnel_transform(
            xp, fft, frames, parameters["z"], parameters["pixel_pitch"],
            parameters["wavelength"],
            use_output_kernel=parameters["Fresnel_use_ouput_kernel"],
            input_kernel=propagation_kernel,
            zero_padding=parameters.get("zero_padding", False),
        )
    elif phase_term is not None:
        if prop_method == "Fresnel":
            holograms = fresnel_transform_with_phase(
                xp,
                fft,
                frames,
                parameters["z"],
                parameters["pixel_pitch"],
                parameters["wavelength"],
                phase_term,
                use_output_kernel=parameters["Fresnel_use_ouput_kernel"],
                zero_padding=parameters.get("zero_padding", False),
            )

        elif prop_method == "AngularSpectrum":
            holograms = angular_spectrum_transform_with_phase(
                xp,
                fft,
                frames,
                parameters["z"],
                parameters["pixel_pitch"],
                parameters["wavelength"],
                phase_term,
                zero_padding=parameters.get("zero_padding", False),
            )

        else:
            raise ValueError(
                f"Unknown propagation method: {prop_method!r}"
            )

    else:
        if prop_method == "Fresnel":
            holograms = fresnel_transform(
                xp,
                fft,
                frames,
                parameters["z"],
                parameters["pixel_pitch"],
                parameters["wavelength"],
                use_output_kernel=parameters["Fresnel_use_ouput_kernel"],
                zero_padding=parameters.get("zero_padding", False),
            )

        elif prop_method == "AngularSpectrum":
            holograms = angular_spectrum_transform(
                xp,
                fft,
                frames,
                parameters["z"],
                parameters["pixel_pitch"],
                parameters["wavelength"],
                zero_padding=parameters.get("zero_padding", False),
            )

        else:
            raise ValueError(
                f"Unknown propagation method: {prop_method!r}"
            )
    # ------------------------------------------------------------
    # PCA accumulation
    # ------------------------------------------------------------
    if parameters.get("pca_compute", False) and (not reference_only or target in {"pca_sum", "pca_sum_ff"}):
        window = parameters.get("pca_time_window", 32)
        image = pca_packet_mean(
            xp, holograms, window, parameters.get("pca_index_range", [0, 16]))
        if parameters.get("pca_flatfield", False):
            output_dict["pca_sum_ff"] = gaussian_flatfield(
                image, parameters.get("registration_flatfield_gw", 1.0),
                backend.gaussian_filter)
        else:
            output_dict["pca_sum"] = image

        if reference_only and target in output_dict:
            return output_dict


    # ------------------------------------------------------------
    # Gaussian Width
    # ------------------------------------------------------------
    if parameters.get("compute_gaussian_width", True) and (not reference_only or parameters.get("registration_image") == "gaussian_width"):
        fs = parameters["sampling_freq"] / (parameters.get("skip_every") or 1)
        spectrum = fourier_time_transform(xp, fft, holograms)
        cutoff = parameters.get("compute_gaussian_width_prefilter_low_freq", 1000.0)
        max_freq = parameters.get("compute_gaussian_width_prefilter_max_freq", 18300.0)
        if cutoff > 0:
            # Apply the amplitude response to preserve phase and the existing
            # Butterworth power response when constructing the final PSD.
            response = butterworth_high_pass_filter(
                xp, xp.ones((spectrum.shape[0], 1, 1), dtype=spectrum.real.dtype),
                cutoff, parameters.get("compute_gaussian_width_prefilter_order", 4), fs,
            )
            spectrum *= xp.sqrt(response)
            if max_freq is not None:
                n = spectrum.shape[0]
                freqs = xp.fft.fftfreq(n, d=1.0/fs)
                mask = xp.abs(freqs) < max_freq
                spectrum *= mask[:,None,None]
        if parameters.get("compute_gaussian_width_svd_filter", False):
            filtered = svd_filter(
                xp, backend.linalg, fft.ifft(spectrum, axis=0, norm="ortho"),
                parameters.get("compute_gaussian_width_svd_threshold", 0),
                filter_mode=parameters.get("compute_gaussian_width_svd_filter_mode", "number_of_values"),
                remove_dc=parameters.get("compute_gaussian_width_svd_remove_dc", False),
                block_size_mib=parameters.get("svd_block_size_mib", 8),
            )
            spectrum = fourier_time_transform(xp, fft, filtered)
            del filtered
        psd = xp.abs(spectrum)
        del spectrum
        xp.square(psd, out=psd)
        output_dict["gaussian_width"] = gaussian_width(xp, psd, fs)
        del psd
        if reference_only and target == "gaussian_width":
            return output_dict
    # ------------------------------------------------------------
    # SVD filtering
    # ------------------------------------------------------------
    svd_summary = {name: None for name in
                   ("pc_sum_static", "pc_sum_dynamic", "svd_eigenvalues", "svd_dc", "svd_dc_spatial")
                   if (name != "svd_dc_spatial" or parameters.get("svd_remove_spatial_dc", False))
                   and ((reference_only and target == name) or
                       (not reference_only and ("outputs" not in parameters or
                                                _output_needed(parameters, name))))}
    if not reference_only and _output_needed(parameters, "eigen_spectrogram"):
        svd_summary["eigen_spectrogram"] = None
    holograms_f = svd_filter(
        backend.xp, backend.linalg, holograms.astype(xp.complex64, copy=False),
        parameters["svd_threshold"] if parameters.get("svd_filter", True) else -1,
        filter_mode=parameters["svd_filter_mode"],
        svd_inverse_selection=parameters.get("svd_inverse_selection", False),
        remove_dc=parameters["svd_remove_dc"],
        remove_spatial_dc=parameters.get("svd_remove_spatial_dc", False),
        block_size_mib=parameters.get("svd_block_size_mib", 8),
        summary=svd_summary if svd_summary else None,
        effective_rank_multiplier=parameters.get("svd_effective_rank_multiplier", 1.0),
        participation_ratio_multiplier=parameters.get("svd_participation_ratio_multiplier", 1.0),
        energy_fraction=parameters.get("svd_energy_fraction", 0.9),
        eigenvalue_weighting=parameters.get("svd_pc_sum_eigenvalue_weighting", True),
        remove_nyquist_modes=parameters.get("svd_remove_nyquist_modes", False),
        nyquist_width_bins=parameters.get("svd_nyquist_width_bins", 2.0),
        nyquist_energy_fraction=parameters.get("svd_nyquist_energy_fraction", 0.5),
    )
    output_dict.update({name: value for name, value in svd_summary.items() if value is not None})
    if reference_only and target in svd_summary:
        return output_dict
    if parameters.get("svd_filter_by_bloc", False):
        holograms_f = svd_filter_by_bloc(
            xp, backend.linalg, holograms_f,
            window_size=parameters.get("svd_filter_by_bloc_window_size", 5),
            threshold=parameters.get("svd_filter_by_bloc_threshold", 0),
            svd_filter_by_bloc_parallel=parameters.get("svd_filter_by_bloc_parallel", False),
            svd_filter_by_bloc_mib_block_size=parameters.get("svd_filter_by_bloc_mib_block_size", 8),
            svd_filter_by_bloc_window_stride=parameters.get("svd_filter_by_bloc_window_stride", 1),
            remove_dc=parameters["svd_remove_dc"],
        )

    del holograms

    # ------------------------------------------------------------
    # Temporal Fourier transform
    # ------------------------------------------------------------
    spectrum_f = None
    if ((reference_only and target == "neg_spectral_entropy") or
            (not reference_only and _output_needed(parameters, "neg_spectral_entropy"))):
        spectrum_f = fourier_time_transform(xp, fft, holograms_f)
        output_dict["neg_spectral_entropy"] = neg_spectral_entropy(
            xp, spectrum_f, parameters["low_freq"], parameters.get("high_freq"),
            parameters["sampling_freq"] / (parameters.get("skip_every") or 1),
        )
        if reference_only:
            return output_dict
    if parameters.get("welch_enabled", False):
        del spectrum_f
        psd = welch_power_spectrum(
            xp, fft, holograms_f,
            batch_size=parameters.get("welch_batch_size", 32),
            stride=parameters.get("welch_stride", 32),
            windowing=parameters.get("welch_windowing"),
        )
    else:
        if spectrum_f is None:
            spectrum_f = fourier_time_transform(xp, fft, holograms_f)
        psd = xp.abs(spectrum_f)
        del spectrum_f
        xp.square(psd, out=psd)
    del holograms_f
    nt_sub = psd.shape[0]

    # ------------------------------------------------------------
    # Frequency filtering
    # ------------------------------------------------------------
    if parameters.get("corner_compensation", False):
        psd = corner_compensation(xp, psd)

    if reference_only:
        output_dict.update(_reference_from_psd(parameters, psd, target))
        return output_dict

    if parameters.get("directional_Doppler_image", False):
        band = parameters.get("directional_Doppler_frequency_band") or (
            parameters["low_freq"], parameters.get("high_freq"))
        output_dict["_directional_Doppler_pos"], output_dict["_directional_Doppler_neg"] = directional(
            xp, backend.gaussian_filter, psd, *band,
            parameters["sampling_freq"] / (parameters.get("skip_every") or 1),
            parameters.get("directional_Doppler_gaussian_width", 35.),
        )

    fs = parameters["sampling_freq"] / (parameters.get("skip_every") or 1)
    orders = [0, 1, 2]
    indices, selected_freqs = frequency_symmetric_filtering(
        xp, fft, nt_sub, fs, parameters["low_freq"], parameters.get("high_freq"),
    )
    images = moments(xp, psd[indices], selected_freqs, orders)
    output_dict.update(zip(("moment0", "moment1", "moment2"), images))
    if "outputs" not in parameters or _output_needed(parameters, "spectrum_line"):
        output_dict["spectrum_line"] = xp.mean(psd, axis=(-2, -1))

    if parameters.get("color_Doppler_image", False):
        for name, default in (("low", [3000, 9000]), ("high", [9000, 18000])):
            band = parameters.get(f"color_Doppler_{name}_frequency_band", default)
            output_dict[f"_color_Doppler_{name}"] = composite_band(
                xp, backend.gaussian_filter, psd, *band, fs,
                parameters.get("registration_flatfield_gw", 1.0))

    if parameters.get("save_spectograms",False) or parameters.get("save_averaged_spectrogram",False):
        output_dict["sh_psd"] = psd # the power spectrum density

    # ------------------------------------------------------------
    # Frequency bands
    # ------------------------------------------------------------
    bands = parameters.get("frequency_bands", [])
    ratio_needed = bool(bands) and _output_needed(parameters, "band_ratio")
    ratio_bands = {}
    for k, (f1, f2) in enumerate(
        bands
    ):
        selected = "outputs" not in parameters or _output_needed(parameters, f"band_{k}_{f1}_{f2}")
        dependency = ratio_needed and k in (0, len(bands) - 1)
        if not selected and not dependency:
            continue
        image = _mean_band(psd, fs, f1, f2)
        if selected:
            output_dict[f"band_{k}_{f1}_{f2}"] = image
        if dependency:
            ratio_bands[k] = image
    if ratio_needed:
        output_dict["band_ratio"] = _band_ratio(ratio_bands[0], ratio_bands[len(bands) - 1])
    if _output_needed(parameters, "cumsum"):
        output_dict["cumsum"] = cumsum_frequency(
            xp, psd, fs, parameters.get("cumsum_threshold", 0.75))

    for k, (f1, f2) in enumerate(parameters.get("moments_frequency_ranges") or ()):
        if "outputs" in parameters and not any(
            _output_needed(parameters, f"{name}_range_{k}_{f1}_{f2}")
            for name in ("moment0", "moment1", "moment2", "moment0ff")
        ):
            continue
        band_moments = _band_moments(psd, fs, f1, f2, [0, 1, 2])
        for order, image in enumerate(band_moments):
            suffix = f"range_{k}_{f1}_{f2}"
            output_dict[f"moment{order}_{suffix}"] = image
        image = band_moments[0]
        output_dict[f"moment0ff_{suffix}"] = gaussian_flatfield(
            image, parameters.get("registration_flatfield_gw", 1.0),
            backend.gaussian_filter,
        )

    del psd

    output_dict["moment0ff"] = gaussian_flatfield(
        output_dict["moment0"],
        parameters.get("registration_flatfield_gw", 1.0),
        backend.gaussian_filter,
    )

    return output_dict


def _fixed_fresnel_kernel(parameters, phase_term):
    """Build the fixed corrected input kernel before scheduling any batches."""
    if phase_term is None or parameters["spatial_propagation"] != "Fresnel":
        return None
    ny, nx = phase_term.shape[-2:]
    return (build_fresnel_kernel_in(
        backend.xp, parameters["z"], tuple(parameters["pixel_pitch"]),
        parameters["wavelength"], ny, nx,
    ) * phase_term).astype(backend.xp.complex64, copy=False)


def _mean_band(psd, sampling_freq, low, high):
    slices = symmetric_frequency_slices(psd.shape[0], sampling_freq, low, high)
    count = sum(part.stop - part.start for part in slices)
    summed = _band_moments(psd, sampling_freq, low, high, [0])[0]
    return summed / count if count else backend.xp.full_like(summed, backend.xp.nan)


def _band_ratio(first, last):
    xp = backend.xp
    valid = xp.isfinite(first) & xp.isfinite(last) & (first != 0)
    ratio = xp.where(valid, last, 0) / xp.where(valid, first, 1)
    return xp.where(xp.isfinite(ratio), ratio, 0)


def _band_moments(psd, sampling_freq, low, high, orders):
    """Keep legacy moment precision/order; use slice sums for plain band power."""
    xp = backend.xp
    if orders != [0]:
        indices, selected_freqs = frequency_symmetric_filtering(
            xp, backend.fft, psd.shape[0], sampling_freq, low, high,
        )
        return moments(xp, psd[indices], selected_freqs, orders)

    image = xp.zeros(psd.shape[1:], dtype=psd.dtype)
    for part in symmetric_frequency_slices(psd.shape[0], sampling_freq, low, high):
        image += xp.sum(psd[part], axis=0)
    return [image]


def _process_shack_hartmann(
    parameters,
    frames,
    output_dict=None,
    diagnostics=None,
    *,
    collect_diagnostics=True,
):
    """
    Compute Shack-Hartmann displacements and fit the Zernike wavefront.

    Returns
    -------
    phase_term : backend array or None
        Complex phase correction term exp(-1j * phase).
    """

    xp = backend.xp
    fft = backend.fft

    _, ny, nx = frames.shape
    prop_method = parameters["spatial_propagation"]

    # ------------------------------------------------------------
    # Construct Shack-Hartmann subapertures
    # ------------------------------------------------------------
    pca_index_range = (parameters.get("shack_hartmann_pca_index_range", [0, 16])
                       if parameters.get("shack_hartmann_image", "moment0") == "pca_sum"
                       else None)
    if prop_method == "Fresnel":
        U = construct_subapertures_fresnel(
            xp,
            fft,
            frames,
            parameters["wavelength"],
            parameters["z"],
            parameters["pixel_pitch"],
            parameters["low_freq"],
            parameters.get("high_freq"),
            parameters["sampling_freq"] / (parameters.get("skip_every") or 1),
            frames.shape[0],
            parameters["shack_hartmann_nx_subap"],
            parameters["shack_hartmann_ny_subap"],
            parameters["shack_hartmann_svd_threshold"],
            sub_aps_process=parameters.get("shack_hartmann_sub_aps_process", "sequential"),
            svd_block_size_mib=parameters.get("svd_block_size_mib", 8),
            svd_regularization=parameters.get("shack_hartmann_svd_regularization", 1e-12),
            pca_index_range=pca_index_range,
        )

    elif prop_method == "AngularSpectrum":
        U = construct_subapertures_angular(
            xp,
            fft,
            frames,
            parameters["wavelength"],
            parameters["z"],
            parameters["pixel_pitch"],
            parameters["low_freq"],
            parameters.get("high_freq"),
            parameters["sampling_freq"] / (parameters.get("skip_every") or 1),
            frames.shape[0],
            parameters["shack_hartmann_nx_subap"],
            parameters["shack_hartmann_ny_subap"],
            parameters["shack_hartmann_svd_threshold"],
            sub_aps_process=parameters.get("shack_hartmann_sub_aps_process", "sequential"),
            svd_block_size_mib=parameters.get("svd_block_size_mib", 8),
            svd_regularization=parameters.get("shack_hartmann_svd_regularization", 1e-12),
            pca_index_range=pca_index_range,
        )

    else:
        raise ValueError(
            f"Unknown propagation method: {prop_method!r}"
        )

    # ------------------------------------------------------------
    # Calculate Shack-Hartmann displacements
    # ------------------------------------------------------------
    shift_diagnostics = {} if output_dict is not None and collect_diagnostics else None
    if parameters.get("shack_hartmann_graph_laplacian", False):
        shifts_y, shifts_x = calculate_displacements_graph_laplacian(
            xp,
            fft,
            U,
            diagnostics=shift_diagnostics,
            pupil_threshold=parameters.get(
                "shack_hartmann_pupil_threshold",
                1.0,
            ),
            deviation_threshold=parameters.get(
                "shack_hartmann_deviation_threshold",
                3.0,
            ),
            shifts_range=parameters.get(
                "shack_hartmann_shifts_pixel_range_threshold",
                20.0,
            ),
        )

    else:
        shifts_y, shifts_x = calculate_displacements(
            xp,
            fft,
            U,
            diagnostics=shift_diagnostics,
            pupil_threshold=parameters.get(
                "shack_hartmann_pupil_threshold",
                1.0,
            ),
            deviation_threshold=parameters.get(
                "shack_hartmann_deviation_threshold",
                3.0,
            ),
            shifts_range=parameters.get(
                "shack_hartmann_shifts_pixel_range_threshold",
                20.0,
            ),
        )

    # ------------------------------------------------------------
    # Optional diagnostic output
    # ------------------------------------------------------------
    if output_dict is not None and collect_diagnostics:
        output_dict.update(shift_diagnostics or {})
        sy, sx, numy, numx = U.shape

        U = xp.transpose(
            U,
            axes=(0, 2, 1, 3),
        )

        output_dict["shack_hartmann_sub_images"] = xp.reshape(
            U,
            (numy * sy, numx * sx),
        )

    del U

    # ------------------------------------------------------------
    # Zernike fit
    # ------------------------------------------------------------
    phase = None

    if parameters.get("shack_hartmann_zernike_fit", True):

        if prop_method == "Fresnel":
            coefs, phase = fit_zernike_fresnel(
                xp,
                ny,
                nx,
                parameters["pixel_pitch"][0],
                parameters["pixel_pitch"][1],
                parameters["wavelength"],
                shifts_y,
                shifts_x,
                parameters.get("shack_hartmann_zernike_fit_modes"),
            )

        else:
            coefs, phase = fit_zernike_angular_spectrum(
                xp,
                ny,
                nx,
                parameters["pixel_pitch"][0],
                parameters["pixel_pitch"][1],
                parameters["wavelength"],
                parameters["z"],
                shifts_y,
                shifts_x,
                parameters.get("shack_hartmann_zernike_fit_modes"),
            )

        if output_dict is not None:
            output_dict["shack_hartmann_zernike_coefs"] = coefs
            output_dict["shack_hartmann_wavefront_phase"] = phase

    if phase is None:
        return None

    if diagnostics is not None:
        diagnostics["shack_hartmann_autofocus_wavefront_color_image"] = (
            plot_phase_with_slopes_rgb(
                backend.to_numpy(phase),
                backend.to_numpy(shifts_y),
                backend.to_numpy(shifts_x),
            )
        )

    # ------------------------------------------------------------
    # Convert phase to correction term
    # This is the fixed wavefront correction that will be reused
    # for all following batches when autofocus is enabled.
    # ------------------------------------------------------------
    phase_term = xp.exp(-1j * phase.astype(xp.float32, copy=False))

    return xp.nan_to_num(
        phase_term,
        nan=0.0,
    )


def _get_autofocus_phase_term(parameters, file_reader, diagnostics=None,
                              reference_frames=None):
    """
    Compute the Shack-Hartmann autofocus correction once from
    the configured reference batch.

    When diagnostics is supplied, populate it with an RGB phase-and-shifts
    image, kept separate from the normal batch outputs.

    Reference batch:
        start = registration_ref_first_frame
        size  = shack_hartmann_autofocus_batch_size (defaults to batch_size)
        reference_frames optionally supplies the already-read raw reference.

    Returns
    -------
    phase_term, coefs : tuple
        Fixed phase correction and fitted coefficients, or (None, None)
        when autofocus is disabled.
    """

    if not parameters.get("shack_hartmann_autofocus", False):
        return None, None

    ref_first_frame = parameters["registration_ref_first_frame"]
    ref_batch_size = parameters.get(
        "shack_hartmann_autofocus_batch_size", parameters["batch_size"]
    )

    logger.info(
        "Running Shack-Hartmann autofocus from reference batch: first_frame=%s, autofocus_batch_size=%s",
        ref_first_frame, ref_batch_size,
    )

    ref_frames = reference_frames
    if ref_frames is None:
        ref_frames = file_reader.read_frames(
            first_frame=ref_first_frame, batch_size=ref_batch_size,
            skip_every=parameters.get("skip_every"),
        )

    if ref_frames.shape[0] == 0:
        raise ValueError(
            "Shack-Hartmann autofocus reference batch is empty."
        )

    ref_frames = backend.to_backend(_frame_stack(ref_frames)).astype(
        backend.xp.float32,
        copy=False,
    )

    # Apply the same 2D filter to the autofocus reference as to all
    # normal processing batches.
    if parameters.get("filter2d", False):
        ref_frames = filter_2d(
            backend.xp,
            backend.fft,
            ref_frames,
            parameters["filter2d_low"],
        )

    # Diagnostics from the autofocus reference are deliberately not
    # appended to the normal batch output because their shape differs
    # from the regular per-batch outputs.
    autofocus_result = {}

    phase_term = _process_shack_hartmann(
        parameters,
        ref_frames,
        output_dict=autofocus_result,
        diagnostics=diagnostics,
        **({"collect_diagnostics": False} if diagnostics is None else {}),
    )

    coefs = autofocus_result.get("shack_hartmann_zernike_coefs")

    if diagnostics is not None and "shack_hartmann_shifts" in autofocus_result:
        diagnostics["shack_hartmann_autofocus_shifts"] = backend.to_numpy(
            autofocus_result["shack_hartmann_shifts"]
        )

    reason = None
    modes = list(parameters.get("shack_hartmann_zernike_fit_modes", [4, 5, 6]))
    threshold = parameters.get("shack_hartmann_autofocus_z4_threshold_rad", None)
    if threshold is None:
        threshold = np.inf
    values = None if coefs is None else backend.to_numpy(coefs)
    phase = autofocus_result.get("shack_hartmann_wavefront_phase")
    if values is None or not np.isfinite(values).all():
        reason = "missing or nonfinite Zernike coefficients"
    elif 4 not in modes:
        reason = "Z4 is absent from the fitted modes"
    elif abs(float(values[modes.index(4)])) > threshold:
        reason = f"Z4={float(values[modes.index(4)]):g} rad exceeds absolute threshold {threshold:g} rad"
    elif phase is None or not bool(backend.xp.isfinite(phase).all()):
        reason = "missing or nonfinite wavefront phase"

    del ref_frames
    del autofocus_result
    del phase
    if reason is not None:
        phase_term = None
    # Release unused autofocus allocations before processing the main batches.
    # The accepted phase correction and coefficients remain available for reuse.
    backend.clear_gpu_memory()
    if reason is not None:
        logger.warning("Shack-Hartmann autofocus correction rejected: %s; continuing without phase correction.", reason)
        return None, coefs

    if phase_term is None:
        raise RuntimeError(
            "Shack-Hartmann autofocus was enabled, but no phase "
            "correction was produced."
        )

    logger.info("Shack-Hartmann autofocus phase correction computed.")

    return phase_term, coefs


def _prepare_batch_frames(parameters, frames, phase_term, result, *, reference_only=False):
    """Apply identical filtering and wavefront corrections to previews and batches."""
    if parameters.get("filter2d", False):
        frames = filter_2d(
            backend.xp,
            backend.fft,
            frames,
            parameters["filter2d_low"],
        )

    # A fixed autofocus correction takes precedence. Rejected autofocus must
    # continue uncorrected rather than falling back to live Shack-Hartmann.
    if (phase_term is None and not parameters.get("shack_hartmann_autofocus", False)) and parameters.get(
        "shack_hartmann",
        False,
    ):
        phase_term = _process_shack_hartmann(
            parameters,
            frames,
            output_dict=result,
            **({"collect_diagnostics": parameters.get("registration_image") == "shack_hartmann_sub_images"}
               if reference_only else {}),
        )
    return frames, phase_term


def _compute_reference_image(parameters, frames, phase_term=None, propagation_kernel=None):
    result = {}
    frames, phase_term = _prepare_batch_frames(parameters, frames, phase_term, result,
                                               reference_only=True)
    result = _process_batch(parameters, frames, phase_term=phase_term, output_dict=result,
                            reference_only=True, propagation_kernel=propagation_kernel)
    return _registration_image(result, parameters)


def _process_one_batch(
    parameters,
    frames,
    registration_ref=None,
    phase_term=None,
    propagation_kernel=None,
):
    """Process a batch, using fixed autofocus or the configured live correction."""
    res = {}
    frames, phase_term = _prepare_batch_frames(parameters, frames, phase_term, res)

    _process_batch(
        parameters,
        frames,
        phase_term=phase_term,
        output_dict=res,
        propagation_kernel=propagation_kernel,
    )

    # ------------------------------------------------------------
    # Image registration
    # ------------------------------------------------------------
    if (
        registration_ref is None
        and parameters.get("image_registration", False)
    ):
        registration_ref = _registration_image(res, parameters)

    if registration_ref is not None:

        shift_y, shift_x = register_images_shifts(
            backend.xp,
            backend.fft,
            registration_ref,
            _registration_image(res, parameters),
            radius=parameters["registration_radius"],
            sub_pixel=parameters["registration_sub_pixel"],
        )

        for key, value in list(res.items()):

            if (
                key in {"cumsum", "neg_spectral_entropy", "gaussian_width", "moment0ff", "moment0", "moment1", "moment2", "sh_psd", "pca_sum", "pca_sum_ff", "pc_sum_static", "pc_sum_dynamic", "svd_dc"}
                or key.startswith(("moment0_range_", "moment1_range_", "moment2_range_", "moment0ff_range_"))
                or "band_" in key or key in {"_color_Doppler_low", "_color_Doppler_high",
                           "_directional_Doppler_pos", "_directional_Doppler_neg"}
            ):
                res[key] = apply_register_images_shifts(
                    backend.xp,
                    value,
                    shift_y=shift_y,
                    shift_x=shift_x,
                    fft=backend.fft,
                    block_size_mib=parameters.get("registration_block_size_mib", 8),
                )

        res["registration"] = backend.xp.stack(
            [
                backend.xp.asarray(shift_y),
                backend.xp.asarray(shift_x),
            ]
        )

    return res, registration_ref


def _store_batch_result(output, key, value, batch_index, num_batches):
    """Allocate each output once, using its first batch's shape and dtype."""
    value = backend.to_numpy(value)
    if key not in output:
        output[key] = np.empty((num_batches, *value.shape), dtype=value.dtype)
    if output[key].shape[1:] != value.shape:
        raise ValueError(
            f"Output {key!r} changed shape from {output[key].shape[1:]} "
            f"to {value.shape} at batch {batch_index}."
        )
    output[key][batch_index] = value


def _prepare_batch_results(res, parameters):
    """Finish backend operations before the scheduler downloads results."""
    res = dict(res)
    if "sh_psd" in res:
        if parameters.get("save_spectograms", False):
            shape = parameters.get("spectrogram_resize_shape", (256, 256))
            order = parameters.get("spectrogram_resize_order", 1)
            value = resize_frames(
                backend.xp, backend.zoom, res["sh_psd"], *shape, order=order
            )
            n_freq, ny, nx = value.shape
            start = int(n_freq * parameters.get("spectrogram_frequency_start", 0.0))
            end = int(n_freq * parameters.get("spectrogram_frequency_end", 0.5))
            value = backend.xp.concatenate((value[:end], value[start + n_freq // 2:]), axis=0)
            binning = parameters.get("spectrogram_frequency_binning", 4)
            res["spectrograms"] = value.reshape(
                value.shape[0] // binning, binning, ny, nx).mean(axis=1)
        if not parameters.get("save_averaged_spectrogram", False):
            del res["sh_psd"]
    return res


def _append_numpy_results(output, res, parameters, batch_index, num_batches):
    for key, value in res.items():
        if key == "sh_psd":
            spectrum = backend.to_numpy(value)
            if "averaged_spectrogram" in output:
                output["averaged_spectrogram"] += spectrum
            else:
                output["averaged_spectrogram"] = spectrum.copy()
        else:
            _store_batch_result(output, key, value, batch_index, num_batches)


def _finalize_spatial_result(result, parameters):
    """Square scalar maps before rendering Doppler colors on the same backend."""
    result = dict(result)
    if parameters.get("square", False):
        for key, value in result.items():
            if (value.ndim == 2 and not key.startswith("shack_hartmann_")
                    and key not in {"registration", "registration_ecc", "eigen_spectrogram"}):
                size = max(value.shape)
                result[key] = resize_frames(backend.xp, backend.zoom, value, size, size)
    # Export the same registered/resized scalar maps used for the HSV composite.
    if "outputs" in parameters:
        for name, internal in (("directional_Doppler_m0_positive", "_directional_Doppler_pos"),
                               ("directional_Doppler_m0_negative", "_directional_Doppler_neg")):
            if internal in result and _output_needed(parameters, name):
                result[name] = result[internal]
    finish_doppler_images(result, backend.xp, parameters)
    return result


def _square_spectrum(spectrum, parameters):
    if parameters.get("square", False):
        size = max(spectrum.shape[-2:])
        return resize_frames(backend.xp, backend.zoom, spectrum, size, size)
    return spectrum


def preview(file_path, parameters, *, save_outputs=True):
    """Return the raw registration image; display-only calls omit unrelated work."""
    return _preview(file_path, parameters, save_output=save_outputs)


def _preview(file_path, parameters, *, save_output=True):
    reader, parameters, _ = _prepare_input(
        file_path, parameters, preview=True, preview_reference=not save_output)
    try:
        return _preview_prepared(reader, parameters, save_output=save_output)
    finally:
        close = getattr(reader, "close", None)
        if close is not None:
            close()
        backend.clear_gpu_memory()


def _preview_prepared(reader, parameters, *, save_output):
    first, size = _reference_batch(parameters)
    raw_frames = reader.read_frames(
        first_frame=first, batch_size=size, skip_every=parameters.get("skip_every"))
    autofocus_frames = None
    if (parameters.get("shack_hartmann_autofocus", False)
            and first == parameters["registration_ref_first_frame"]
            and size == parameters.get("shack_hartmann_autofocus_batch_size", parameters["batch_size"])):
        autofocus_frames = raw_frames
    diagnostics = {} if save_output else None
    phase, coefs = _get_autofocus_phase_term(
        parameters, reader, diagnostics=diagnostics, reference_frames=autofocus_frames)
    kernel = _fixed_fresnel_kernel(parameters, phase)
    frames = backend.to_backend(_frame_stack(raw_frames)).astype(backend.xp.float32, copy=False)
    if not save_output:
        reference = _compute_reference_image(parameters, frames, phase, kernel)
        return backend.to_numpy(reference).copy()

    # Saved previews keep the full first-batch output bundle. The returned
    # image still describes the actual registration reference, on its raw grid.
    same_batch = (first, size) == (parameters["first_frame"], parameters["batch_size"])
    reference = None
    if not same_batch:
        reference = backend.to_numpy(_compute_reference_image(parameters, frames, phase, kernel)).copy()
        frames = backend.to_backend(_frame_stack(reader.read_frames(
            first_frame=parameters["first_frame"], batch_size=parameters["batch_size"],
            skip_every=parameters.get("skip_every"),
        ))).astype(backend.xp.float32, copy=False)
    result, batch_reference = _process_one_batch(
        parameters, frames, phase_term=phase, propagation_kernel=kernel)
    if reference is None:
        reference = backend.to_numpy(batch_reference if batch_reference is not None
                                     else _registration_image(result, parameters)).copy()
    if coefs is not None:
        result["shack_hartmann_autofocus_zernike_coefs"] = backend.to_numpy(coefs)
    result = _finalize_spatial_result(result, parameters)
    if "sh_psd" in result and "outputs" not in parameters:
        result["sh_psd"] = _square_spectrum(result["sh_psd"], parameters)
    output = {key: backend.to_numpy(value) for key, value in result.items()}
    output.update(diagnostics)
    if "outputs" in parameters:
        output = _prepare_batch_results(result, parameters)
        with DefaultOutput(reader, parameters, custom_relative_path="preview") as destination:
            destination.add_batch({key: backend.to_numpy(value) for key, value in output.items()
                                   if key not in {"sh_psd", "shack_hartmann_autofocus_zernike_coefs"}}, 0)
            if "sh_psd" in output:
                destination.write_static("averaged_spectrogram", backend.to_numpy(
                    _square_spectrum(output["sh_psd"], parameters)))
            if coefs is not None:
                destination.write_static("shack_hartmann_autofocus_zernike_coefs", backend.to_numpy(coefs))
            for key, value in (diagnostics or {}).items():
                destination.write_static(key, backend.to_numpy(value))
    else:
        for name in ("svd_eigenvalues", "svd_dc_spatial"):
            if name in output:
                output[name] = output[name][None, :]
        save_outputs(file_reader=reader, output=output, parameters=parameters,
                     custom_relative_path="preview",
                     num_saving_workers=parameters.get("num_saving_workers", 0),
                     saving_queue_depth=parameters.get("saving_queue_depth"))
    return reference


def process(file_path, parameters, progress_callback=None):
    check_cancelled(progress_callback)
    file_reader, parameters, batch_indices = _prepare_input(file_path, parameters)
    if not batch_indices:
        return

    if "outputs" in parameters:
        with DefaultOutput(file_reader, parameters) as destination:
            _process_to_output(file_reader, parameters, batch_indices,
                               destination, progress_callback)
    elif parameters.get("live_saving", True):
        with OutputClass(file_reader, parameters) as destination:
            _process_to_output(file_reader, parameters, batch_indices,
                               destination, progress_callback)
    else:
        _process_to_output(file_reader, parameters, batch_indices,
                           None, progress_callback)


def _process_to_output(file_reader, parameters, batch_indices, destination,
                       progress_callback):
    check_cancelled(progress_callback)
    batch_size = parameters["batch_size"]
    first_frame = parameters["first_frame"]
    buffered = (destination is None or not parameters.get("live_saving", True)
                or parameters.get("image_registration_with_ecc", False))
    output = {}

    registration_ref = None
    explicit_reference = parameters.get("image_registration", False) and (
        parameters["registration_ref_first_frame"] != first_frame
        or parameters["registration_ref_batch_size"] != batch_size
    )
    ref_frames = None
    if explicit_reference:
        ref_frames = backend.to_backend(_frame_stack(file_reader.read_frames(
            first_frame=parameters["registration_ref_first_frame"],
            batch_size=parameters["registration_ref_batch_size"],
            skip_every=parameters.get("skip_every"),
        ))).astype(backend.xp.float32, copy=False)

    autofocus_diagnostics = {}
    autofocus_frames = None
    if (ref_frames is not None and parameters.get("shack_hartmann_autofocus", False)
            and parameters.get("shack_hartmann_autofocus_batch_size", batch_size)
            == parameters["registration_ref_batch_size"]):
        autofocus_frames = ref_frames
    autofocus_phase_term, auto_coefs = _get_autofocus_phase_term(
        parameters, file_reader, diagnostics=autofocus_diagnostics,
        reference_frames=autofocus_frames,
    )
    propagation_kernel = _fixed_fresnel_kernel(parameters, autofocus_phase_term)
    if explicit_reference:
        registration_ref = _compute_reference_image(
            parameters, ref_frames, autofocus_phase_term, propagation_kernel)
    del ref_frames, autofocus_frames

    def process_batch(frames, reference):
        return _process_one_batch(
            parameters, frames, registration_ref=reference,
            phase_term=autofocus_phase_term, propagation_kernel=propagation_kernel,
        )

    aggregates = {}
    ecc_enabled = parameters.get("image_registration_with_ecc", False)

    def prepare_result(result):
        result = _prepare_batch_results(result, parameters)
        if backend.is_gpu and "sh_psd" in result:
            spectrum = result.pop("sh_psd")
            if "averaged_spectrogram" not in aggregates:
                aggregates["averaged_spectrogram"] = spectrum.copy()
            else:
                aggregates["averaged_spectrogram"] += spectrum
        if not ecc_enabled:
            result = _finalize_spatial_result(result, parameters)
        return result

    def consume_result(index, result):
        if "outputs" in parameters and not ecc_enabled:
            result = {key: value for key, value in result.items()
                      if key == "sh_psd" or _output_needed(parameters, key)}
        if buffered:
            _append_numpy_results(output, result, parameters, index, len(batch_indices))
            return
        # Add a temporary batch axis for the shared NumPy collector.
        current = {}
        _append_numpy_results(current, result, parameters, 0, 1)
        to_save = {}
        for key, value in current.items():
            if key == "averaged_spectrogram":
                if key in output:
                    output[key] += value
                else:
                    output[key] = value
            else:
                value = value[0]
                to_save[key] = value
        destination.add_batch(to_save, index)

    registration_ref = run_batches(
        file_reader, batch_indices, batch_size, process_batch, consume_result,
        skip_every=parameters.get("skip_every"),
        registration_ref=registration_ref,
        registration_enabled=parameters.get("image_registration", False),
        workers=parameters.get("numpy_num_workers", 8),
        cupy_async=parameters.get("cupy_async", True),
        cupy_prefetch_depth=parameters.get("cupy_prefetch_depth", 4),
        prepare_result=prepare_result,
        progress_callback=progress_callback,
    )

    check_cancelled(progress_callback)
    if "averaged_spectrogram" in aggregates:
        output["averaged_spectrogram"] = backend.to_numpy(_square_spectrum(
            aggregates.pop("averaged_spectrogram"), parameters))
    elif "averaged_spectrogram" in output:
        output["averaged_spectrogram"] = backend.to_numpy(_square_spectrum(
            output["averaged_spectrogram"], parameters))

    if "averaged_spectrogram" in output:
        output["averaged_spectrogram"] /= len(batch_indices)

    logger.debug("Output keys: %s", output.keys())

    if auto_coefs is not None:
        output["shack_hartmann_autofocus_zernike_coefs"] = backend.to_numpy(auto_coefs)

    if "averaged_spectrogram" in output:
        output["averaged_spectrogram"] = np.squeeze(output["averaged_spectrogram"]) # This aggregate has no batch axis.

    # ------------------------------------------------------------
    # ECC Image Registration at the end
    # ------------------------------------------------------------

    if parameters.get("image_registration_with_ecc", False):
        logger.info("Running Registration ECC algo:")
        registration_ecc = register_with_ecc(_registration_image(output, parameters, stacked=True),radius=parameters.get("registration_ecc_radius",0.8),iterations=300,eps=1e-6, progress_callback=progress_callback, ecc_min_threshold=parameters.get("registration_ecc_min_threshold",0.7))


        for key in output :
            check_cancelled(progress_callback)
            if (
                key in {"cumsum", "neg_spectral_entropy", "gaussian_width", "moment0ff", "moment0", "moment1", "moment2", "pca_sum", "pca_sum_ff", "pc_sum_static", "pc_sum_dynamic", "svd_dc"}
                or key.startswith(("moment0_range_", "moment1_range_", "moment2_range_", "moment0ff_range_"))
                or "band_" in key or key in {"_color_Doppler_low", "_color_Doppler_high",
                                            "_directional_Doppler_pos", "_directional_Doppler_neg"}
            ):
                output[key] = apply_ecc_registration(output[key], registration_ecc, background="mean")

        output["registration_ecc"] = registration_ecc
        logger.info("Registration calculated.")


    if ecc_enabled:
        # ECC is a CPU operation. Transfer only one corrected batch at a time
        # for resizing/rendering, then release its backend allocations.
        static_names = {"averaged_spectrogram", "shack_hartmann_autofocus_zernike_coefs"}
        temporal = {key: value for key, value in output.items() if key not in static_names}
        finished = {}
        for index in range(len(batch_indices)):
            check_cancelled(progress_callback)
            current = {key: backend.to_backend(value[index]) for key, value in temporal.items()}
            for key, value in _finalize_spatial_result(current, parameters).items():
                _store_batch_result(finished, key, value, index, len(batch_indices))
        output = {key: value for key, value in output.items() if key in static_names}
        output.update(finished)

    # The fixed autofocus correction is no longer needed.
    del autofocus_phase_term

    backend.clear_gpu_memory()

    check_cancelled(progress_callback)
    if destination is None:
        output.update(autofocus_diagnostics)
        save_outputs(file_reader=file_reader, output=output, parameters=parameters,
                     num_saving_workers=parameters.get("num_saving_workers", 0),
                     saving_queue_depth=parameters.get("saving_queue_depth"))
        return

    static_names = {"averaged_spectrogram", "shack_hartmann_autofocus_zernike_coefs"}
    if buffered:
        temporal = {key: value for key, value in output.items() if key not in static_names}
        for t in range(len(batch_indices)):
            check_cancelled(progress_callback)
            destination.add_batch({key: value[t] for key, value in temporal.items()}, t)
    for key, value in output.items():
        check_cancelled(progress_callback)
        if not buffered or key in static_names:
            destination.write_static(key, value)
    for key, value in autofocus_diagnostics.items():
        check_cancelled(progress_callback)
        destination.write_static(key, value)
    check_cancelled(progress_callback)
