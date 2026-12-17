"""Argument parsing for the HoloDoppler command-line interface."""

import argparse
import ast
import sys
import warnings
from pathlib import Path
from typing import Any, List, Optional

from holodoppler.config import load_pipeline_defaults
from holodoppler.config.validation import VALIDATORS

GUI_COMMAND = "gui"


def _existing_file(value: str) -> Path:
    """Validate that a file path exists."""
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"File does not exist: {path}")
    return path


def _existing_input(value: str) -> Path:
    """Validate that the input is a file or directory."""
    path = Path(value).expanduser().resolve()
    if not (path.is_file() or path.is_dir()):
        raise argparse.ArgumentTypeError(f"Input file or folder does not exist: {path}")
    return path


class _ListConstants(ast.NodeTransformer):
    """Allow CLI boolean/null spellings inside otherwise literal lists."""

    def visit_Name(self, node):
        constants = {"true": True, "false": False, "null": None}
        if node.id.lower() in constants:
            return ast.Constant(value=constants[node.id.lower()])
        return node


def _convert_dynamic_value(value: str) -> Any:
    """Convert scalar values and bracketed literal lists; preserve other strings."""
    stripped = value.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        try:
            expression = _ListConstants().visit(ast.parse(stripped, mode="eval"))
            result = ast.literal_eval(expression)
        except (SyntaxError, ValueError, TypeError):
            pass  # Preserve malformed/nonliteral values just like other strings.
        else:
            if isinstance(result, list):
                return result

    if value.lower() == "null":
        return None

    try:
        return int(value)
    except ValueError:
        pass

    try:
        return float(value)
    except ValueError:
        pass

    if stripped.lower() in ("true", "false"):
        return stripped.lower() == "true"
    return value


def _assignment(text: str):
    key, separator, value = text.partition("=")
    if not separator or not key.isidentifier():
        raise argparse.ArgumentTypeError("Expected KEY=VALUE")
    if key == "pipeline_name":
        raise argparse.ArgumentTypeError("Select the pipeline with --pipeline")
    return key, _convert_dynamic_value(value)


def _build_main_parser(legacy_keys=()) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="holodoppler", allow_abbrev=False,
                                     description="Run HoloDoppler. No arguments opens the GUI.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(GUI_COMMAND, help="Open the graphical interface.")
    for name in ("preview", "process"):
        command = commands.add_parser(name, allow_abbrev=False,
                                      help=f"Run the {name} pipeline.")
        command.add_argument("filepath", metavar="INPUT", nargs="?", type=_existing_input,
                             help="Recording or directory of .holo and .cine files (non-recursive).")
        command.add_argument("legacy_config", nargs="?", type=_existing_file, help=argparse.SUPPRESS)
        command.add_argument("--list", "--batch", dest="batch", metavar="FILE", type=_existing_file,
                             help="Read one recording or directory per line instead of INPUT.")
        command.add_argument("-c", "--config", type=_existing_file, help="YAML or JSON settings.")
        command.add_argument("-p", "--pipeline", choices=sorted(VALIDATORS),
                             help="Override the configured pipeline (default: default).")
        command.add_argument("--backend", choices=("auto", "numpy", "cupy"))
        command.add_argument("--set", dest="settings", action="append", type=_assignment,
                             metavar="KEY=VALUE", default=[],
                             help="Repeat to override parameters, e.g. --set zero_padding='[10, 10]'.")
        command.add_argument("--traceback", action="store_true",
                             help="Show CLI exception tracebacks in the terminal.")
        for key in legacy_keys:
            command.add_argument(f"--{key}", dest=f"legacy_{key}", nargs="?", const=True,
                                 type=_convert_dynamic_value, default=argparse.SUPPRESS,
                                 help=argparse.SUPPRESS)
    return parser


def _legacy_keys(argv):
    """Register deprecated parameter flags only when a caller uses them."""
    options = {arg.partition("=")[0] for arg in argv if arg.startswith("--")}
    options -= {"--list", "--batch", "--config", "--pipeline", "--backend",
                "--set", "--traceback", "--help"}
    if not options:
        return set()
    known = set().union(*(load_pipeline_defaults(name) for name in VALIDATORS))
    return {key for key in known if f"--{key}" in options}


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    argv = sys.argv[1:] if argv is None else argv
    legacy_keys = _legacy_keys(argv)
    parser = _build_main_parser(legacy_keys)
    args = parser.parse_args(argv or [GUI_COMMAND])
    if args.command == GUI_COMMAND:
        return args

    if args.batch and args.filepath and args.filepath.suffix.lower() in {".yaml", ".yml", ".json"}:
        if args.legacy_config:
            parser.error("multiple configurations supplied")
        args.legacy_config, args.filepath = args.filepath, None
    if bool(args.batch) == bool(args.filepath):
        parser.error("provide either INPUT or --list FILE")
    if args.legacy_config:
        if args.config:
            parser.error("multiple configurations supplied")
        warnings.warn("Positional configs are deprecated. Use --config.", FutureWarning)
        args.config = args.legacy_config

    args.dynamic_options = {key: getattr(args, f"legacy_{key}") for key in legacy_keys
                            if hasattr(args, f"legacy_{key}")}
    if args.dynamic_options:
        warnings.warn("Direct parameter flags are deprecated. Use --set KEY=VALUE.", FutureWarning)
    args.dynamic_options.update(args.settings)
    return args
