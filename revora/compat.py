"""Compatibility entry points for the former command names."""

import sys


def _run(old_name: str) -> int | None:
    print(f"The {old_name} command is now `revora`; use `revora` going forward.",
          file=sys.stderr)
    from revora.cli import main

    sys.argv[0] = "revora"
    return main()


def sellbird_main() -> int | None:
    return _run("sellbird")


def harvey_main() -> int | None:
    return _run("harvey")
