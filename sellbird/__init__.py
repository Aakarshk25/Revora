"""Compatibility namespace for code importing the former ``sellbird`` package."""

import sys
from importlib import import_module, util
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from pathlib import Path

import revora as _revora

__path__ = [str(Path(__file__).parent), *_revora.__path__]


class _AliasLoader(Loader):
    def __init__(self, target: str):
        self.target = target

    def create_module(self, spec):
        return import_module(self.target)

    def exec_module(self, module):
        pass


class _AliasFinder(MetaPathFinder):
    """Keep legacy imports bound to the same module objects as Revora."""

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(__name__ + ".") or fullname == __name__ + ".__main__":
            return None
        target_name = "revora" + fullname[len(__name__):]
        target_spec = util.find_spec(target_name)
        if target_spec is None:
            return None
        return ModuleSpec(
            fullname,
            _AliasLoader(target_name),
            is_package=target_spec.submodule_search_locations is not None,
        )


sys.meta_path.insert(0, _AliasFinder())
