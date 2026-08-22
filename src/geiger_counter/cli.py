#!/usr/bin/env python3
"""Command-line interfaces for the Geiger counter library."""

from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="geiger-counter",
        description="Geiger counter audio simulations and event sonification.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser(
        "network",
        add_help=False,
        help="sonify incoming network traffic",
        description="Run the network packet Geiger counter.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    namespace, command_arguments = parser.parse_known_args(arguments)

    if namespace.command == "network":
        from .network import main as network_main

        return network_main(command_arguments, prog="geiger-counter network")

    parser.error(f"unknown command: {namespace.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
