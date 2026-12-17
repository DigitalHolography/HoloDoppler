from holodoppler.logging import logger


def update_from_holo_footer(
    parameters,
    holofooter,
):
    """Update processing parameters using a HoloVibes footer.

    Parameters whose value is ``"use_holovibes"`` are replaced with the
    corresponding values found in the HoloVibes metadata.

    The original function name is retained for compatibility.
    """
    if holofooter is None:
        return parameters

    try:
        compute_settings = holofooter[
            "compute_settings"
        ]

        image_rendering = compute_settings[
            "image_rendering"
        ]

        info = holofooter[
            "info"
        ]

        # ------------------------------------------------------------------
        # Wavelength
        # ------------------------------------------------------------------

        if parameters.get(
            "wavelength"
        ) == "use_holovibes":
            parameters["wavelength"] = (
                image_rendering["lambda"]
            )

        # ------------------------------------------------------------------
        # Spatial propagation
        # ------------------------------------------------------------------

        if parameters.get(
            "spatial_propagation"
        ) == "use_holovibes":

            holovibes_transform = image_rendering[
                "space_transformation"
            ]

            if holovibes_transform == "FRESNELTR":
                parameters[
                    "spatial_propagation"
                ] = "Fresnel"

            elif holovibes_transform == "ANGULARTR":
                parameters[
                    "spatial_propagation"
                ] = "AngularSpectrum"

            else:
                logger.warning(
                    "Couldn't parse spatial transform name "
                    "in HoloVibes footer "
                    f"({holovibes_transform!r}); "
                    "using Fresnel."
                )

                parameters[
                    "spatial_propagation"
                ] = "Fresnel"

        # ------------------------------------------------------------------
        # Propagation distance
        # ------------------------------------------------------------------

        if parameters.get(
            "z"
        ) == "use_holovibes":
            parameters["z"] = image_rendering[
                "propagation_distance"
            ]

        # ------------------------------------------------------------------
        # Pixel pitch
        # ------------------------------------------------------------------

        if parameters.get(
            "pixel_pitch"
        ) == "use_holovibes":

            pixel_pitch = info[
                "pixel_pitch"
            ]

            parameters["pixel_pitch"] = (
                pixel_pitch["y"] * 1e-6,
                pixel_pitch["x"] * 1e-6,
            )

        # ------------------------------------------------------------------
        # Sampling frequency
        # ------------------------------------------------------------------

        if parameters.get(
            "sampling_freq"
        ) == "use_holovibes":

            parameters[
                "sampling_freq"
            ] = info["camera_fps"]

        # ------------------------------------------------------------------
        # High frequency
        # ------------------------------------------------------------------

        if parameters.get(
            "high_freq"
        ) == "use_holovibes":

            parameters[
                "high_freq"
            ] = info["camera_fps"] / 2

    except (
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        logger.warning("Issue from HoloVibes footer: %s", exc)

    return parameters



def update_from_cine_metadata(
        parameters,
        metadata
    ):

    # ------------------------------------------------------------------
    # Pixel pitch
    # ------------------------------------------------------------------

    if parameters.get(
        "pixel_pitch"
    ) == "use_metadata":

        parameters["pixel_pitch"] = (
            1/metadata.extra["biYPelsPerMeter"],
            1/metadata.extra["biXPelsPerMeter"],
        )

    # ------------------------------------------------------------------
    # Sampling frequency
    # ------------------------------------------------------------------

    if parameters.get(
        "sampling_freq"
    ) == "use_metadata":

        parameters[
            "sampling_freq"
        ] = metadata.extra["FrameRate"]
    # ------------------------------------------------------------------
    # High frequency
    # ------------------------------------------------------------------

    if parameters.get(
        "high_freq"
    ) == "use_metadata":

        parameters[
            "high_freq"
        ] = metadata.extra["FrameRate"] / 2
    
    return parameters


def resolve_metadata(parameters, file_reader):
    """Fill metadata-dependent parameters from an open reader.

    A parameter left as the sentinel ``"use_holovibes"`` or ``"use_metadata"``
    is replaced with the value carried by the input file. Dispatching on the
    reader keeps the format-specific branches in one place instead of repeated
    in every pipeline.

    Parameters
    ----------
    parameters:
        Processing parameters. Mutated in place and returned.
    file_reader:
        An open reader; its ``extension`` selects the metadata source.

    Returns
    -------
    dict
        The same parameters mapping.
    """
    extension = getattr(file_reader, "extension", None)

    if extension == ".holo":
        update_from_holo_footer(parameters, file_reader.footer)

    if extension == ".cine":
        update_from_cine_metadata(parameters, file_reader.header)

    parameters.update(resolve_frequency_bounds(parameters))

    return parameters


def resolve_frequency_bounds(parameters):
    """Resolve symbolic Hz upper bounds after acquisition metadata is known."""
    from math import isfinite, nextafter, inf
    from numbers import Real

    def upper(value):
        if not isinstance(value, str) or value not in ("nyquist", "end"):
            return value
        fs = parameters.get("sampling_freq")
        step = parameters.get("skip_every")
        if step is None:
            step = 1
        if any(isinstance(v, bool) or not isinstance(v, Real) or not isfinite(v)
               or v <= 0 for v in (fs, step)):
            raise ValueError(f"{value} requires positive numeric sampling_freq and skip_every")
        limit = fs / step / 2
        # The next representable float includes Nyquist under a strict upper test.
        return limit if value == "nyquist" else nextafter(limit, inf)

    def band(pair):
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            return type(pair)((pair[0], upper(pair[1])))
        return pair

    resolved = dict(parameters)
    for key in ("high_freq", "compute_gaussian_width_prefilter_max_freq"):
        if key in resolved:
            resolved[key] = upper(resolved[key])
    for key in ("frequency_bands", "moments_frequency_ranges"):
        pairs = resolved.get(key)
        if isinstance(pairs, (list, tuple)):
            resolved[key] = type(pairs)(band(pair) for pair in pairs)
    for key in ("color_Doppler_low_frequency_band", "color_Doppler_high_frequency_band",
                "directional_Doppler_frequency_band"):
        if key in resolved:
            resolved[key] = band(resolved[key])
    return resolved


def resolve_derived_parameters(p):
    """Derive pipeline settings after resolving acquisition metadata."""
    from numbers import Real
    name = p["pipeline_name"]
    if name == "default":
        from holodoppler.saving.default_output import computation_parameters
        p = computation_parameters(p)
    elif name == "fast":
        from .validation.fast import FFT_MAPS, PCA_MAPS
        if isinstance(p["pixel_pitch"], Real):
            p["pixel_pitch"] = (p["pixel_pitch"],) * 2
        if p["outputs"] == "auto":
            maps = FFT_MAPS if p["mode"] == "fft" else PCA_MAPS
            p["outputs"] = {key: ["h5"] for key in maps}
    elif name == "lsci":
        p["batch_size"] = p["lsci_time_window_size"]
        p["output_frame_stride"] = p["batch_stride"] = p["lsci_time_window_stride"]
    elif name == "sliding_shack_hartmann":
        p.setdefault("registration_ref_first_frame", p["first_frame"])
        if p["registration_ref_batch_size"] is None:
            p["registration_ref_batch_size"] = p["batch_size"]
    return p
