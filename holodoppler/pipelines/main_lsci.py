"""Sliding space?time speckle contrast and common saving."""
from contextlib import nullcontext

import numpy as np

from holodoppler import backend
from holodoppler.core.pipeline import prepare_input
from holodoppler.core.batching import calculate_batch_indices
from holodoppler.core.image_utils import resize_frames
from holodoppler.core.processing import run_batches
from holodoppler.core.progress import check_cancelled
from holodoppler.core.registration import apply_ecc_registration, register_with_ecc
from holodoppler.saving import OutputClass, save_outputs


def _contrast(frames, p):
    xp = backend.xp
    if backend.is_gpu:
        from cupyx.scipy.ndimage import uniform_filter
    else:
        from scipy.ndimage import uniform_filter
    frames = xp.asarray(frames, dtype=xp.float64)
    if frames.ndim == 2:
        frames = frames[None, ...]
    mean = frames.mean(axis=0)
    second = (frames * frames).mean(axis=0)
    size = p["lsci_pixel_window_size"]
    if size > 1:
        mode = p["lsci_pixel_window_boundary_mode"]
        cval = p["lsci_pixel_window_boundary_cval"]
        mean = uniform_filter(mean, size=size, mode=mode, cval=cval)
        second = uniform_filter(second, size=size, mode=mode, cval=cval * cval)
    std = xp.sqrt(xp.maximum(second - mean * mean, 0))
    ratio = std / xp.maximum(mean, 1e-6)
    low, high = xp.percentile(ratio, [1, 99])
    ratio = xp.clip(ratio, low, high)
    return {"STD": std.astype(xp.float32), "MEAN": mean.astype(xp.float32),
            "RATIO": ratio.astype(xp.float32)}


def _run_batches(reader, p, indices, preview_mode,
                 progress_callback, save_output):
    check_cancelled(progress_callback)
    if preview_mode:
        indices = indices[:1]
    preview_key = "RATIO"
    buffered = preview_mode or not p["live_saving"] or p["image_registration_with_ecc"]
    output = {}
    emitted = 0
    context = (OutputClass(reader, p)
               if p["live_saving"] and not preview_mode else nullcontext(None))
    with context as destination:
        def process_batch(frames, reference):
            return _contrast(frames, p), reference

        def square(value):
            if p["square"]:
                size = max(value.shape[-2:])
                value = resize_frames(backend.xp, backend.zoom,
                                      backend.to_backend(value), size, size)
            return backend.to_numpy(value)

        def consume(index, result):
            nonlocal emitted
            result = {key: backend.to_numpy(value) for key, value in result.items()}
            if not (p["image_registration_with_ecc"] and not preview_mode):
                result = {key: square(value) for key, value in result.items()}
            if buffered:
                for key, value in result.items():
                    output.setdefault(key, []).append(value)
            else:
                destination.add_batch(result, emitted)
            emitted += 1

        run_batches(
            reader, indices, p["batch_size"], process_batch, consume,
            registration_enabled=p["image_registration"],
            workers=p["numpy_num_workers"], cupy_async=p["cupy_async"],
            cupy_prefetch_depth=p["cupy_prefetch_depth"],
            skip_every=p["skip_every"], progress_callback=progress_callback,
        )
        check_cancelled(progress_callback)
        if buffered:
            output = {key: np.stack(values) for key, values in output.items()}
            if p["image_registration_with_ecc"] and not preview_mode:
                registration = register_with_ecc(
                    output[preview_key], radius=p["registration_ecc_radius"],
                    iterations=300, eps=1e-6, progress_callback=progress_callback,
                    ecc_min_threshold=p["registration_ecc_min_threshold"],
                )
                for key, value in output.items():
                    check_cancelled(progress_callback)
                    output[key] = square(apply_ecc_registration(
                        value, registration, background="mean"))
                output["registration_ecc"] = registration
            if destination is not None:
                for index in range(emitted):
                    check_cancelled(progress_callback)
                    destination.add_batch({key: value[index] for key, value in output.items()}, index)
            elif not preview_mode or save_output:
                check_cancelled(progress_callback)
                target_dir = save_outputs(
                    file_reader=reader,
                    output=({key: value[0] for key, value in output.items()}
                            if preview_mode else output),
                    parameters=p, custom_relative_path="preview" if preview_mode else None,
                    num_saving_workers=p["num_saving_workers"],
                    saving_queue_depth=p["saving_queue_depth"],
                )
        check_cancelled(progress_callback)
        if preview_mode:
            return output[preview_key][0]
        return str(destination.target_dir if destination is not None else target_dir)


def _run(file_path, parameters, preview_mode=False, progress_callback=None, *, save_output=True):
    reader, p = prepare_input(file_path, parameters)
    indices = calculate_batch_indices(
        p["first_frame"], p["end_frame"], p["batch_size"],
        p["batch_stride"], reader.total_frames, skip_every=p["skip_every"],
    )
    if not indices:
        return None
    return _run_batches(reader, p, indices, preview_mode, progress_callback, save_output)


def preview(file_path, parameters, *, save_outputs=True):
    return _run(file_path, parameters, preview_mode=True, save_output=save_outputs)


def process(file_path, parameters, progress_callback=None):
    return _run(file_path, parameters, progress_callback=progress_callback)
