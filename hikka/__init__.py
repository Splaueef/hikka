"""Compatibility package: Hikka is now Rotkern.

``hikka`` and every ``hikka.<name>`` are the same module objects as ``rotkern``
and ``rotkern.<name>``, so modules and scripts written for Hikka keep working,
and ``python -m hikka`` still starts the userbot.
"""

# Rotkern is a fork of Hikka Userbot
# You can redistribute it and/or modify it under the terms of the GNU AGPLv3
# 🔑 https://www.gnu.org/licenses/agpl-3.0.html

import importlib
import importlib.abc
import importlib.util
import sys

_LEGACY = __name__
_TARGET = "rotkern"


class _AliasLoader(importlib.abc.Loader):
    def __init__(self, target: str):
        self._target = target
        self._module = None
        self._attrs = {}

    def create_module(self, spec):
        self._module = importlib.import_module(self._target)
        # The import system overwrites these on the module it gets; they are put
        # back in exec_module, so the module still knows its real name
        self._attrs = {
            name: getattr(self._module, name)
            for name in ("__spec__", "__loader__", "__package__", "__path__")
            if hasattr(self._module, name)
        }
        return self._module

    def exec_module(self, module):
        for name, value in self._attrs.items():
            setattr(module, name, value)


class _AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        # hikka.__main__ is this package's own file, the one `python -m hikka` runs
        if not fullname.startswith(_LEGACY + ".") or fullname == _LEGACY + ".__main__":
            return None

        real = _TARGET + fullname[len(_LEGACY) :]
        if importlib.util.find_spec(real) is None:
            return None

        return importlib.util.spec_from_loader(fullname, _AliasLoader(real))


if not any(isinstance(finder, _AliasFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, _AliasFinder())

# Without the dependencies the package can't be imported yet; __main__ installs
# them, as rotkern does
try:
    import rotkern as _rotkern
except ImportError:  # pragma: no cover
    _rotkern = None

if _rotkern is not None:
    for _name, _module in list(sys.modules.items()):
        if _name.startswith(_TARGET + "."):
            sys.modules.setdefault(_LEGACY + _name[len(_TARGET) :], _module)

    # Expose rotkern's own attributes (e.g. ``hikka.__version__``) here as well
    for _name in dir(_rotkern):
        if not _name.startswith("__"):
            globals().setdefault(_name, getattr(_rotkern, _name))
