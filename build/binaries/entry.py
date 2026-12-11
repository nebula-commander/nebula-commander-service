"""PyInstaller entry point for the frozen ncclient binary (build/binaries/ncclient.spec).

A stub rather than ncclient/cli.py itself: cli.py uses absolute `ncclient.*` imports,
which need the repo root (not the package directory) on sys.path.
"""
from ncclient.cli import main

if __name__ == "__main__":
    main()
