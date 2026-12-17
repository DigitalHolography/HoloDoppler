from holodoppler.logging import configure_logging, ensure_standard_streams


def main() -> int:
    configure_logging()
    ensure_standard_streams()

    from holodoppler.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
