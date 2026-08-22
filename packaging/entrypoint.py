"""PyInstaller entry point for the native command application."""

from geiger_counter.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
