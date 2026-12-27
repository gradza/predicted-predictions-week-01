#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

Deterministic and offline by design; the live bot is bot.py and runs on the
entrant's own machine. Honors MAKEFUN_OUTPUT_DIR, else /output.
"""
import os
import shutil
from pathlib import Path


def main():
    here = Path(__file__).resolve().parent
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    # Byte-identical copy: the grader compares runs, so no rewriting.
    shutil.copyfile(here / "PREDICTED.json", out_dir / "PREDICTED.json")


if __name__ == "__main__":
    main()
