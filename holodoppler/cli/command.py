"""HoloDoppler command-line execution module."""

from enum import Enum
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple, Union

from holodoppler.config import load_config
from holodoppler.logging import configure_logging, logger
from holodoppler.pipelines import pipelines
from .parser import GUI_COMMAND, parse_args


PREVIEW_PREFIX = "preview_"

EXIT_SUCCESS = 0
EXIT_FAILURE = 1


class PipelineMode(str, Enum):
    """Application pipeline modes."""

    PREVIEW = "preview"
    PROCESS = "process"


def _run_pipeline(
    file_path: Path,
    parameters: Union[dict, Path, str],
    mode: PipelineMode,
    *,
    progress_callback=None,
    warning_callback=None,
    save_outputs=True,
) -> Any:
    """Execute a pipeline with the given parameters."""
    configure_logging()
    action = "Preview" if mode == PipelineMode.PREVIEW else "Processing"
    logger.info("%s started: %s", action, file_path)
    if not isinstance(parameters, dict):
        parameters = load_config(parameters)

    parameters = {"pipeline_name": "default", **parameters}

    if not isinstance(parameters["pipeline_name"], str):
        raise ValueError("pipeline_name must be a string")

    if mode == PipelineMode.PREVIEW:
        pipeline_name = f"{PREVIEW_PREFIX}{parameters['pipeline_name']}"
    else:
        pipeline_name = parameters["pipeline_name"]

    pipeline_func: Optional[Callable] = pipelines.get(pipeline_name)

    if pipeline_func is None:
        available_pipelines = [
            name for name in pipelines if not name.startswith(PREVIEW_PREFIX)
        ]
        preview_pipelines = [
            name[len(PREVIEW_PREFIX):]
            for name in pipelines
            if name.startswith(PREVIEW_PREFIX)
        ]

        if mode == PipelineMode.PREVIEW:
            error_msg = (
                f"Unknown preview pipeline: '{pipeline_name}'.\n"
                f"Available preview pipelines: {preview_pipelines}\n"
                f"Available process pipelines: {available_pipelines}"
            )
        else:
            error_msg = (
                f"Unknown pipeline: '{pipeline_name}'.\n"
                f"Available pipelines: {available_pipelines}"
            )

        raise ValueError(error_msg)

    logger.debug("Using pipeline: %s", pipeline_name)
    preview_options = {"save_outputs": False} if mode == PipelineMode.PREVIEW and not save_outputs else {}
    result = pipeline_func(
        file_path,
        parameters,
        progress_callback=progress_callback,
        warning_callback=warning_callback,
        **preview_options,
    )
    logger.info("%s complete: %s", action, file_path)
    logger.debug("Pipeline result type: %s", type(result).__name__)
    return result


def preview(file_path: Path, parameters: Union[dict, Path, str], *, save_outputs: bool = True) -> Any:
    """Run a preview, optionally omitting all saved preview outputs."""
    return _run_pipeline(file_path, parameters, PipelineMode.PREVIEW, save_outputs=save_outputs)


def process(
    file_path: Path,
    parameters: Union[dict, Path, str],
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    warning_callback: Optional[Callable[[str, str], None]] = None,
) -> Any:
    """Run the process pipeline.

    ``progress_callback`` can be a callable ``ProgressReporter`` carrying a stop
    event. Cancellation raises ``ProcessingCancelled`` after resource cleanup.
    Ordinary progress callbacks retain their existing behavior.
    """
    return _run_pipeline(
        file_path,
        parameters,
        PipelineMode.PROCESS,
        progress_callback=progress_callback,
        warning_callback=warning_callback,
    )


def _recordings(batch_path: Path) -> List[Path]:
    try:
        return sorted(
            (path for path in batch_path.iterdir()
             if path.suffix.lower() in {".holo", ".cine"} and path.is_file()),
            key=lambda path: path.name,
        )
    except OSError as exc:
        raise SystemExit(f"Error reading batch folder '{batch_path}': {exc}") from exc


def _read_batch_file(batch_file: Path) -> List[Path]:
    """Read and validate input paths from a batch file."""
    paths: List[Path] = []

    try:
        with batch_file.open("r", encoding="utf-8") as file:
            for line_num, line in enumerate(file, 1):
                line = line.strip()

                if not line or line.startswith("#"):
                    continue

                path = Path(line).expanduser().resolve()

                if path.is_dir():
                    recordings = _recordings(path)
                    if not recordings:
                        logger.warning("No recordings in %s. Skipping.", path)
                    paths.extend(recordings)
                    continue
                if not path.is_file():
                    logger.warning(
                        "Line %s in batch file '%s': File does not exist: %s. Skipping.",
                        line_num, batch_file, path,
                    )
                    continue

                paths.append(path)

    except OSError as exc:
        raise SystemExit(f"Error reading batch file '{batch_file}': {exc}") from exc

    if not paths:
        raise SystemExit(
            f"No valid file paths found in batch file: {batch_file}\n"
            "Please ensure the file contains at least one valid input file."
        )

    return paths


def _read_batch_paths(batch_path: Path) -> List[Path]:
    """Read a file list or collect supported files directly inside a folder."""
    if not batch_path.is_dir():
        return _read_batch_file(batch_path)

    paths = _recordings(batch_path)
    if not paths:
        raise SystemExit(f"No .holo or .cine files found in batch folder: {batch_path}")
    return paths


def _batch_process(
    file_paths: List[Path],
    parameters: dict,
    mode: PipelineMode,
    *,
    traceback: bool = False,
) -> int:
    """Process multiple files and return a failure exit code if any fail."""
    success_count = 0
    errors: List[Tuple[Path, str]] = []
    total = len(file_paths)

    for idx, file_path in enumerate(file_paths, 1):
        logger.info("Processing file %s/%s: %s", idx, total, file_path.name)

        try:
            _run_pipeline(file_path, parameters.copy(), mode)
            success_count += 1

        except Exception as exc:
            errors.append((file_path, str(exc)))
            logger.exception("Failed: %s: %s", file_path.name, exc,
                             extra={"hide_console_traceback": not traceback})

    logger.info(
        "Batch processing complete (%s mode): %s total, %s successful, %s failed",
        mode.value, total, success_count, len(errors),
    )

    if errors:
        logger.error("Failed files: %s", ", ".join(path.name for path, _error in errors))

    return EXIT_FAILURE if errors else EXIT_SUCCESS


def _apply_cli_overrides(parameters: dict, args) -> dict:
    """Apply standard and dynamic CLI overrides."""
    parameters = {"pipeline_name": "default", **parameters, **args.dynamic_options}
    if args.pipeline:
        parameters["pipeline_name"] = args.pipeline

    if args.backend is not None:
        parameters["backend"] = args.backend

    return parameters


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    configure_logging()
    traceback = False
    try:
        args = parse_args(argv)
        traceback = getattr(args, "traceback", False)

        if args.command == GUI_COMMAND:
            from holodoppler.ui import UI

            UI().mainloop()
            return EXIT_SUCCESS

        if args.config and not args.config.is_file():
            raise SystemExit(f"Error: Config file does not exist: {args.config}")
        config = load_config(args.config) if args.config else {}
        if not isinstance(config, dict):
            raise ValueError("Configuration must be a mapping")
        parameters = _apply_cli_overrides(config, args)
        mode = PipelineMode(args.command)
        if args.batch or args.filepath.is_dir():
            paths = _read_batch_paths(args.batch or args.filepath)
            return _batch_process(paths, parameters, mode, traceback=traceback)

        _run_pipeline(args.filepath, parameters, mode)
        return EXIT_SUCCESS

    except SystemExit as exc:
        if isinstance(exc.code, str):
            logger.error("%s", exc.code)
            return EXIT_FAILURE
        raise
    except KeyboardInterrupt:
        logger.warning("Operation cancelled by user.")
        return EXIT_FAILURE
    except Exception as exc:
        logger.exception("Operation failed: %s", exc,
                         extra={"hide_console_traceback": not traceback})
        return EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
