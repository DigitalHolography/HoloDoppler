import numpy as np

from holodoppler import backend
from holodoppler.config.prepare import prepare_parameters
from holodoppler.core.batching import calculate_batch_indices
from holodoppler.core.doppler_images import composite_band, directional, finish_doppler_images
from holodoppler.core.filtering import (
    pca_packet_mean,
    corner_compensation,
    filter_2d,
    remove_twin_image,
    fourier_time_transform,
    fft_frequencies,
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
from holodoppler.core.phase_evm import phase_evm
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
from holodoppler.saving.default_output import selected_formats
from holodoppler.logging import logger
from holodoppler.saving import (
    DefaultOutput,
    save_outputs,
    calculate_fps,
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
    if parameters["image_registration"]:
        return parameters["registration_ref_first_frame"], parameters["registration_ref_batch_size"]
    return parameters["first_frame"], parameters["batch_size"]


def _prepare_input(file_path, parameters, *, preview=False, preview_reference=False):
    reader = FileReader(file_path)
    try:
        parameters = prepare_parameters(parameters, reader)
        backend.set_backend(parameters["backend"])
        skip = parameters["skip_every"]
        if parameters["image_registration"]:
            _validate_reference_batch(reader, parameters["registration_ref_first_frame"],
                                      parameters["registration_ref_batch_size"],
                                      "Registration reference", skip)
        if parameters["shack_hartmann_autofocus"]:
            _validate_reference_batch(reader, parameters["registration_ref_first_frame"],
                                      parameters["shack_hartmann_autofocus_batch_size"],
                                      "Autofocus reference", skip)
        if preview:
            first, size = (_reference_batch(parameters) if preview_reference else
                           (parameters["first_frame"], parameters["batch_size"]))
            _validate_reference_batch(reader, first, size, "Preview", skip)
            indices = range(first, first + 1)
        else:
            indices = calculate_batch_indices(
                parameters["first_frame"], parameters["end_frame"],
                parameters["batch_size"], parameters["batch_stride"], reader.total_frames,
                skip_every=skip,
            )
    except Exception:
        if hasattr(reader, "close"):
            reader.close()
        raise
    return reader, parameters, indices



def _registration_image(result, parameters, *, stacked=False):
    key = parameters["registration_image"]
    if getattr(result.get(key), "ndim", None) not in ((2, 3) if stacked else (2,)):
        logger.warning("Registration image %r unavailable; using moment0ff", key)
        key = "moment0ff"
    return result[key]


def _reference_output_key(parameters, result):
    """Resolve against outputs that a normal, unregistered batch can produce."""
    key = parameters["registration_image"]
    if getattr(result.get(key), "ndim", None) == 2:
        return key
    available = {"moment0", "moment0ff", "moment1", "moment2", "neg_spectral_entropy"}
    if parameters["twin_image_removal"]:
        available.add("moment0_twin_removed")
    available.add("cumsum")
    if parameters["frequency_bands"]:
        available.add("band_ratio")
    available.update({"pc_sum_static", "pc_sum_dynamic", "svd_dc"})
    if parameters["compute_gaussian_width"]:
        available.add("gaussian_width")
    if parameters["pca_compute"]:
        available.add("pca_sum_ff" if parameters["pca_flatfield"] else "pca_sum")
    if parameters["directional_Doppler_image"]:
        available.update({"_directional_Doppler_pos", "_directional_Doppler_neg"})
    if parameters["color_Doppler_image"]:
        available.update({"_color_Doppler_low", "_color_Doppler_high"})
    for index, (low, high) in enumerate(parameters["frequency_bands"]):
        available.add(f"band_{index}_{low}_{high}")
    for index, (low, high) in enumerate(parameters["moments_frequency_ranges"] or ()):
        available.update(f"{name}_range_{index}_{low}_{high}"
                         for name in ("moment0", "moment1", "moment2", "moment0ff"))
    return key if key in available else "moment0ff"


def _correct_moment0(parameters, image):
    return remove_twin_image(
        backend.xp, backend.gaussian_filter, image,
        iterations=parameters["twin_image_iterations"],
        strength=parameters["twin_image_strength"],
        sigma=parameters["twin_image_sigma"],
    )


def _reference_from_psd(parameters, psd, target):
    """Compute just the selected image, retaining normal-batch precision."""
    xp = backend.xp
    fs = parameters["sampling_freq"] / (parameters["skip_every"] or 1)

    if target == "cumsum":
        return {target: cumsum_frequency(xp, psd, fs, parameters["cumsum_threshold"])}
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
        return gaussian_flatfield(image, parameters["registration_flatfield_gw"],
                                  backend.gaussian_filter)

    if target == "moment0_twin_removed":
        image = selected_moment(parameters["low_freq"], parameters["high_freq"], 0)
        return {target: _correct_moment0(parameters, image)}
    if target in {"moment0", "moment0ff", "moment1", "moment2"}:
        order = 0 if target == "moment0ff" else int(target[-1])
        image = selected_moment(parameters["low_freq"], parameters["high_freq"], order)
        return ({"moment0": image, "moment0ff": flatfield(image)}
                if target == "moment0ff" else {target: image})
    if target.startswith("_directional_Doppler_"):
        band = parameters["directional_Doppler_frequency_band"] or (
            parameters["low_freq"], parameters["high_freq"])
        positive, negative = directional(xp, backend.gaussian_filter, psd, *band, fs,
                                        parameters["directional_Doppler_gaussian_width"])
        return {target: positive if target.endswith("pos") else negative}
    if target.startswith("_color_Doppler_"):
        name = target.rsplit("_", 1)[1]
        band = parameters[f"color_Doppler_{name}_frequency_band"]
        return {target: composite_band(
            xp, backend.gaussian_filter, psd, *band, fs,
            parameters["registration_flatfield_gw"])}
    for index, (low, high) in enumerate(parameters["frequency_bands"]):
        if target == f"band_{index}_{low}_{high}":
            slices = symmetric_frequency_slices(psd.shape[0], fs, low, high)
            count = sum(part.stop - part.start for part in slices)
            image = _band_moments(psd, fs, low, high, [0])[0]
            return {target: image / count if count else xp.full_like(image, xp.nan)}
    for index, (low, high) in enumerate(parameters["moments_frequency_ranges"] or ()):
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
            zero_padding=parameters["zero_padding"],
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
                zero_padding=parameters["zero_padding"],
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
                zero_padding=parameters["zero_padding"],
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
                zero_padding=parameters["zero_padding"],
            )

        elif prop_method == "AngularSpectrum":
            holograms = angular_spectrum_transform(
                xp,
                fft,
                frames,
                parameters["z"],
                parameters["pixel_pitch"],
                parameters["wavelength"],
                zero_padding=parameters["zero_padding"],
            )

        else:
            raise ValueError(
                f"Unknown propagation method: {prop_method!r}"
            )
    # ------------------------------------------------------------
    # PCA accumulation
    # ------------------------------------------------------------
    if parameters["pca_compute"] and (not reference_only or target in {"pca_sum", "pca_sum_ff"}):
        window = parameters["pca_time_window"]
        image = pca_packet_mean(
            xp, holograms, window, parameters["pca_index_range"])
        if parameters["pca_flatfield"]:
            output_dict["pca_sum_ff"] = gaussian_flatfield(
                image, parameters["registration_flatfield_gw"],
                backend.gaussian_filter)
        else:
            output_dict["pca_sum"] = image

        if reference_only and target in output_dict:
            return output_dict


    # ------------------------------------------------------------
    # Gaussian Width
    # ------------------------------------------------------------
    if parameters["compute_gaussian_width"] and (not reference_only or parameters["registration_image"] == "gaussian_width"):
        fs = parameters["sampling_freq"] / (parameters["skip_every"] or 1)
        spectrum = fourier_time_transform(xp, fft, holograms)
        cutoff = parameters["compute_gaussian_width_prefilter_low_freq"]
        max_freq = parameters["compute_gaussian_width_prefilter_max_freq"]
        if cutoff > 0:
            # Apply the amplitude response to preserve phase and the existing
            # Butterworth power response when constructing the final PSD.
            response = butterworth_high_pass_filter(
                xp, xp.ones((spectrum.shape[0], 1, 1), dtype=spectrum.real.dtype),
                cutoff, parameters["compute_gaussian_width_prefilter_order"], fs,
            )
            spectrum *= xp.sqrt(response)
            if max_freq is not None:
                n = spectrum.shape[0]
                freqs = fft_frequencies(xp.fft, n, fs)
                mask = xp.abs(freqs) < max_freq
                spectrum *= mask[:,None,None]
        if parameters["compute_gaussian_width_svd_filter"]:
            filtered = svd_filter(
                xp, backend.linalg, fft.ifft(spectrum, axis=0, norm="ortho"),
                parameters["compute_gaussian_width_svd_threshold"],
                filter_mode=parameters["compute_gaussian_width_svd_filter_mode"],
                remove_dc=parameters["compute_gaussian_width_svd_remove_dc"],
                block_size_mib=parameters["svd_block_size_mib"],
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
                   if (name != "svd_dc_spatial" or parameters["svd_remove_spatial_dc"])
                   and ((reference_only and target == name) or
                       (not reference_only and _output_needed(parameters, name)))}
    if not reference_only and _output_needed(parameters, "eigen_spectrogram"):
        svd_summary["eigen_spectrogram"] = None
    holograms_f = svd_filter(
        backend.xp, backend.linalg, holograms.astype(xp.complex64, copy=False),
        parameters["svd_threshold"] if parameters["svd_filter"] else -1,
        filter_mode=parameters["svd_filter_mode"],
        svd_inverse_selection=parameters["svd_inverse_selection"],
        remove_dc=parameters["svd_remove_dc"],
        remove_spatial_dc=parameters["svd_remove_spatial_dc"],
        block_size_mib=parameters["svd_block_size_mib"],
        summary=svd_summary if svd_summary else None,
        effective_rank_multiplier=parameters["svd_effective_rank_multiplier"],
        participation_ratio_multiplier=parameters["svd_participation_ratio_multiplier"],
        energy_fraction=parameters["svd_energy_fraction"],
        eigenvalue_weighting=parameters["svd_pc_sum_eigenvalue_weighting"],
        remove_nyquist_modes=parameters["svd_remove_nyquist_modes"],
        nyquist_width_bins=parameters["svd_nyquist_width_bins"],
        nyquist_energy_fraction=parameters["svd_nyquist_energy_fraction"],
    )
    output_dict.update({name: value for name, value in svd_summary.items() if value is not None})
    if reference_only and target in svd_summary:
        return output_dict
    if parameters["svd_filter_by_bloc"]:
        holograms_f = svd_filter_by_bloc(
            xp, backend.linalg, holograms_f,
            window_size=parameters["svd_filter_by_bloc_window_size"],
            threshold=parameters["svd_filter_by_bloc_threshold"],
            svd_filter_by_bloc_parallel=parameters["svd_filter_by_bloc_parallel"],
            svd_filter_by_bloc_mib_block_size=parameters["svd_filter_by_bloc_mib_block_size"],
            svd_filter_by_bloc_window_stride=parameters["svd_filter_by_bloc_window_stride"],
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
            xp, spectrum_f, parameters["low_freq"], parameters["high_freq"],
            parameters["sampling_freq"] / (parameters["skip_every"] or 1),
        )
        if reference_only:
            return output_dict
    if parameters["welch_enabled"]:
        del spectrum_f
        psd = welch_power_spectrum(
            xp, fft, holograms_f,
            batch_size=parameters["welch_batch_size"],
            stride=parameters["welch_stride"],
            windowing=parameters["welch_windowing"],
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
    if parameters["corner_compensation"]:
        psd = corner_compensation(xp, psd)

    if reference_only:
        output_dict.update(_reference_from_psd(parameters, psd, target))
        return output_dict

    if parameters["directional_Doppler_image"]:
        band = parameters["directional_Doppler_frequency_band"] or (
            parameters["low_freq"], parameters["high_freq"])
        output_dict["_directional_Doppler_pos"], output_dict["_directional_Doppler_neg"] = directional(
            xp, backend.gaussian_filter, psd, *band,
            parameters["sampling_freq"] / (parameters["skip_every"] or 1),
            parameters["directional_Doppler_gaussian_width"],
        )

    fs = parameters["sampling_freq"] / (parameters["skip_every"] or 1)
    orders = [0, 1, 2]
    indices, selected_freqs = frequency_symmetric_filtering(
        xp, fft, nt_sub, fs, parameters["low_freq"], parameters["high_freq"],
    )
    images = moments(xp, psd[indices], selected_freqs, orders)
    output_dict.update(zip(("moment0", "moment1", "moment2"), images))
    if parameters["twin_image_removal"] and _output_needed(parameters, "moment0_twin_removed"):
        output_dict["moment0_twin_removed"] = _correct_moment0(parameters, images[0])
    if _output_needed(parameters, "spectrum_line"):
        output_dict["spectrum_line"] = xp.mean(psd, axis=(-2, -1))

    if parameters["color_Doppler_image"]:
        for name in ("low", "high"):
            band = parameters[f"color_Doppler_{name}_frequency_band"]
            output_dict[f"_color_Doppler_{name}"] = composite_band(
                xp, backend.gaussian_filter, psd, *band, fs,
                parameters["registration_flatfield_gw"])

    if parameters["save_spectograms"] or parameters["save_averaged_spectrogram"]:
        output_dict["sh_psd"] = psd # the power spectrum density

    # ------------------------------------------------------------
    # Frequency bands
    # ------------------------------------------------------------
    bands = parameters["frequency_bands"]
    ratio_needed = bool(bands) and _output_needed(parameters, "band_ratio")
    ratio_bands = {}
    for k, (f1, f2) in enumerate(
        bands
    ):
        selected = _output_needed(parameters, f"band_{k}_{f1}_{f2}")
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
            xp, psd, fs, parameters["cumsum_threshold"])

    for k, (f1, f2) in enumerate(parameters["moments_frequency_ranges"] or ()):
        if not any(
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
            image, parameters["registration_flatfield_gw"],
            backend.gaussian_filter,
        )

    del psd

    output_dict["moment0ff"] = gaussian_flatfield(
        output_dict["moment0"],
        parameters["registration_flatfield_gw"],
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
    pca_index_range = (parameters["shack_hartmann_pca_index_range"]
                       if parameters["shack_hartmann_image"] == "pca_sum"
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
            parameters["high_freq"],
            parameters["sampling_freq"] / (parameters["skip_every"] or 1),
            frames.shape[0],
            parameters["shack_hartmann_nx_subap"],
            parameters["shack_hartmann_ny_subap"],
            parameters["shack_hartmann_svd_threshold"],
            sub_aps_process=parameters["shack_hartmann_sub_aps_process"],
            svd_block_size_mib=parameters["svd_block_size_mib"],
            svd_regularization=parameters["shack_hartmann_svd_regularization"],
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
            parameters["high_freq"],
            parameters["sampling_freq"] / (parameters["skip_every"] or 1),
            frames.shape[0],
            parameters["shack_hartmann_nx_subap"],
            parameters["shack_hartmann_ny_subap"],
            parameters["shack_hartmann_svd_threshold"],
            sub_aps_process=parameters["shack_hartmann_sub_aps_process"],
            svd_block_size_mib=parameters["svd_block_size_mib"],
            svd_regularization=parameters["shack_hartmann_svd_regularization"],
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
    if parameters["shack_hartmann_graph_laplacian"]:
        shifts_y, shifts_x = calculate_displacements_graph_laplacian(
            xp,
            fft,
            U,
            diagnostics=shift_diagnostics,
            pupil_threshold=parameters["shack_hartmann_pupil_threshold"],
            deviation_threshold=parameters["shack_hartmann_deviation_threshold"],
            shifts_range=parameters["shack_hartmann_shifts_pixel_range_threshold"],
        )

    else:
        shifts_y, shifts_x = calculate_displacements(
            xp,
            fft,
            U,
            diagnostics=shift_diagnostics,
            pupil_threshold=parameters["shack_hartmann_pupil_threshold"],
            deviation_threshold=parameters["shack_hartmann_deviation_threshold"],
            shifts_range=parameters["shack_hartmann_shifts_pixel_range_threshold"],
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

    if parameters["shack_hartmann_zernike_fit"]:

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
                parameters["shack_hartmann_zernike_fit_modes"],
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
                parameters["shack_hartmann_zernike_fit_modes"],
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
        size  = shack_hartmann_autofocus_batch_size
        reference_frames optionally supplies the already-read raw reference.

    Returns
    -------
    phase_term, coefs : tuple
        Fixed phase correction and fitted coefficients, or (None, None)
        when autofocus is disabled.
    """

    if not parameters["shack_hartmann_autofocus"]:
        return None, None

    ref_first_frame = parameters["registration_ref_first_frame"]
    ref_batch_size = parameters["shack_hartmann_autofocus_batch_size"]

    logger.info(
        "Running Shack-Hartmann autofocus from reference batch: first_frame=%s, autofocus_batch_size=%s",
        ref_first_frame, ref_batch_size,
    )

    ref_frames = reference_frames
    if ref_frames is None:
        ref_frames = file_reader.read_frames(
            first_frame=ref_first_frame, batch_size=ref_batch_size,
            skip_every=parameters["skip_every"],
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
    if parameters["filter2d"]:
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
    modes = list(parameters["shack_hartmann_zernike_fit_modes"])
    threshold = parameters["shack_hartmann_autofocus_z4_threshold_rad"]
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
    if parameters["filter2d"]:
        frames = filter_2d(
            backend.xp,
            backend.fft,
            frames,
            parameters["filter2d_low"],
        )

    # A fixed autofocus correction takes precedence. Rejected autofocus must
    # continue uncorrected rather than falling back to live Shack-Hartmann.
    if (phase_term is None and not parameters["shack_hartmann_autofocus"]) and parameters["shack_hartmann"]:
        phase_term = _process_shack_hartmann(
            parameters,
            frames,
            output_dict=result,
            **({"collect_diagnostics": parameters["registration_image"] == "shack_hartmann_sub_images"}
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
        and parameters["image_registration"]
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
                key in {"cumsum", "neg_spectral_entropy", "gaussian_width", "moment0ff", "moment0", "moment0_twin_removed", "moment1", "moment2", "sh_psd", "pca_sum", "pca_sum_ff", "pc_sum_static", "pc_sum_dynamic", "svd_dc"}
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
                    block_size_mib=parameters["registration_block_size_mib"],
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
        if parameters["save_spectograms"]:
            shape = parameters["spectrogram_resize_shape"]
            order = parameters["spectrogram_resize_order"]
            value = resize_frames(
                backend.xp, backend.zoom, res["sh_psd"], *shape, order=order
            )
            n_freq, ny, nx = value.shape
            start = int(n_freq * parameters["spectrogram_frequency_start"])
            end = int(n_freq * parameters["spectrogram_frequency_end"])
            value = backend.xp.concatenate((value[:end], value[start + n_freq // 2:]), axis=0)
            binning = parameters["spectrogram_frequency_binning"]
            res["spectrograms"] = value.reshape(
                value.shape[0] // binning, binning, ny, nx).mean(axis=1)
        if not parameters["save_averaged_spectrogram"]:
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
    if parameters["square"]:
        for key, value in result.items():
            if (value.ndim == 2 and not key.startswith("shack_hartmann_")
                    and key not in {"registration", "registration_ecc", "eigen_spectrogram"}):
                size = max(value.shape)
                result[key] = resize_frames(backend.xp, backend.zoom, value, size, size)
    # Export the same registered/resized scalar maps used for the HSV composite.
    for name, internal in (("directional_Doppler_m0_positive", "_directional_Doppler_pos"),
                           ("directional_Doppler_m0_negative", "_directional_Doppler_neg")):
        if internal in result and _output_needed(parameters, name):
            result[name] = result[internal]
    finish_doppler_images(result, backend.xp, parameters)
    return result


def _square_spectrum(spectrum, parameters):
    if parameters["square"]:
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
        first_frame=first, batch_size=size, skip_every=parameters["skip_every"])
    autofocus_frames = None
    if (parameters["shack_hartmann_autofocus"]
            and first == parameters["registration_ref_first_frame"]
            and size == parameters["shack_hartmann_autofocus_batch_size"]):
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
            skip_every=parameters["skip_every"],
        ))).astype(backend.xp.float32, copy=False)
    result, batch_reference = _process_one_batch(
        parameters, frames, phase_term=phase, propagation_kernel=kernel)
    if reference is None:
        reference = backend.to_numpy(batch_reference if batch_reference is not None
                                     else _registration_image(result, parameters)).copy()
    if coefs is not None:
        result["shack_hartmann_autofocus_zernike_coefs"] = backend.to_numpy(coefs)
    result = _finalize_spatial_result(result, parameters)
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
    return reference


def process(file_path, parameters, progress_callback=None):
    check_cancelled(progress_callback)
    file_reader, parameters, batch_indices = _prepare_input(file_path, parameters)
    if not batch_indices:
        return

    with DefaultOutput(file_reader, parameters) as destination:
        _process_to_output(file_reader, parameters, batch_indices,
                           destination, progress_callback)


def _process_to_output(file_reader, parameters, batch_indices, destination,
                       progress_callback):
    check_cancelled(progress_callback)
    batch_size = parameters["batch_size"]
    first_frame = parameters["first_frame"]
    buffered = (destination is None or not parameters["live_saving"]
                or parameters["image_registration_with_ecc"])
    output = {}

    evm_requested = bool(selected_formats(parameters, "moment0ff_evm") & {"avi", "mp4"})
    evm_frames = {}

    registration_ref = None
    explicit_reference = parameters["image_registration"] and (
        parameters["registration_ref_first_frame"] != first_frame
        or parameters["registration_ref_batch_size"] != batch_size
    )
    ref_frames = None
    if explicit_reference:
        ref_frames = backend.to_backend(_frame_stack(file_reader.read_frames(
            first_frame=parameters["registration_ref_first_frame"],
            batch_size=parameters["registration_ref_batch_size"],
            skip_every=parameters["skip_every"],
        ))).astype(backend.xp.float32, copy=False)

    autofocus_diagnostics = {}
    autofocus_frames = None
    if (ref_frames is not None and parameters["shack_hartmann_autofocus"]
            and parameters["shack_hartmann_autofocus_batch_size"]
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
    ecc_enabled = parameters["image_registration_with_ecc"]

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
        if not ecc_enabled:
            result = {key: value for key, value in result.items()
                      if key == "sh_psd" or _output_needed(parameters, key)
                      or (evm_requested and key == "moment0ff")}
        if buffered:
            _append_numpy_results(output, result, parameters, index, len(batch_indices))
            return
        # Add a temporary batch axis for the shared NumPy collector.
        current = {}
        _append_numpy_results(current, result, parameters, 0, 1)
        if evm_requested:
            _store_batch_result(evm_frames, "moment0ff", current["moment0ff"][0],
                                index, len(batch_indices))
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
        skip_every=parameters["skip_every"],
        registration_ref=registration_ref,
        registration_enabled=parameters["image_registration"],
        workers=parameters["numpy_num_workers"],
        cupy_async=parameters["cupy_async"],
        cupy_prefetch_depth=parameters["cupy_prefetch_depth"],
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

    if parameters["image_registration_with_ecc"]:
        logger.info("Running Registration ECC algo:")
        registration_ecc = register_with_ecc(_registration_image(output, parameters, stacked=True),radius=parameters["registration_ecc_radius"],iterations=300,eps=1e-6, progress_callback=progress_callback, ecc_min_threshold=parameters["registration_ecc_min_threshold"])


        for key in output :
            check_cancelled(progress_callback)
            if (
                key in {"cumsum", "neg_spectral_entropy", "gaussian_width", "moment0ff", "moment0", "moment0_twin_removed", "moment1", "moment2", "pca_sum", "pca_sum_ff", "pc_sum_static", "pc_sum_dynamic", "svd_dc"}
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
    if evm_requested:
        logger.info("Running phase EVM on completed moment0ff sequence")
        source = output["moment0ff"] if buffered else evm_frames["moment0ff"]
        enhanced = phase_evm(source, fps=calculate_fps(parameters),
                             progress_callback=progress_callback)
        if buffered:
            output["moment0ff_evm"] = enhanced
        else:
            for index, frame in enumerate(enhanced):
                check_cancelled(progress_callback)
                destination.add_batch({"moment0ff_evm": frame}, index)

    if destination is None:
        output.update(autofocus_diagnostics)
        save_outputs(file_reader=file_reader, output=output, parameters=parameters,
                     num_saving_workers=parameters["num_saving_workers"],
                     saving_queue_depth=parameters["saving_queue_depth"])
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
