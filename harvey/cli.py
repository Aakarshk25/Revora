"""Compatibility entry point for the former ``harvey`` command."""

import sys
from pathlib import Path

from harvey import NOTICE


def _find_revora():
    """An editable install made before the rename only maps the ``harvey``
    package, so after a plain ``git pull`` Python can't see ``revora``
    until ``pip install -e .`` runs again. It sits next to this package in
    the same checkout, so point Python at the checkout."""
    try:
        import revora  # noqa: F401
    except ModuleNotFoundError:
        checkout = Path(__file__).resolve().parent.parent
        if (checkout / "revora" / "__init__.py").is_file():
            sys.path.insert(0, str(checkout))


def main():
    print(NOTICE, file=sys.stderr)
    _find_revora()
    from revora.cli import main as revora_main
    sys.argv[0] = "revora"
    return revora_main()
