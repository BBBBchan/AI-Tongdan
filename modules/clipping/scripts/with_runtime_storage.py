#!/usr/bin/env python3
"""Run a standalone worker/tool with caches and scratch files in data/runtime."""
import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clipper.config import Settings
from clipper.runtime_paths import configure_runtime_environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("provide a command after --")
    data_dir = args.data_dir if args.data_dir is not None else Settings.from_env().data_dir
    configure_runtime_environment(data_dir)
    os.execvpe(command[0], command, os.environ)


if __name__ == "__main__":
    main()
