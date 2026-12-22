"""Load a project's own Python source as it is on disk, without cached bytecode.

Python reuses a ``.pyc`` when the source's size and whole-second modification time match,
so a file saved twice within a second can keep its older code until the next edit. Here
the project's files are always compiled from what they contain, and no ``.pyc`` is read or
written for them. Installed packages keep Python's cache.
"""

from __future__ import annotations

import site
import sys
import sysconfig
from importlib.machinery import ModuleSpec, SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import CodeType, ModuleType

_INSTALLED_NAMES = frozenset({"site-packages", "dist-packages"})
# Discovery imports a shared module again for each flow file; the same bytes compile once.
_compiled: dict[str, tuple[bytes, CodeType]] = {}


def installed_directories() -> tuple[Path, ...]:
    """The folders of the standard library and of installed packages."""
    paths = sysconfig.get_paths()
    named = [
        Path(path)
        for path in (
            *(paths[key] for key in ("stdlib", "platstdlib", "purelib", "platlib")),
            *site.getsitepackages(),
            site.getusersitepackages(),
        )
    ]
    # An interpreter behind a link imports from the linked name.
    return tuple({*named, *(path.resolve() for path in named)})


class ProjectSourceLoader(SourceFileLoader):
    """Compiles the file's current bytes; never touches ``__pycache__``."""

    def get_code(self, fullname: str) -> CodeType:
        path = self.get_filename(fullname)
        source = self.get_data(path)
        known = _compiled.get(path)
        if known is None or known[0] != source:
            known = _compiled[path] = (source, self.source_to_code(source, path))
        return known[1]


class _ProjectSourceFinder:
    """Asks the other finders, then swaps the loader of a module that is not installed."""

    def __init__(self) -> None:
        # Avalanche itself may run from a source checkout.
        own = Path(__file__).resolve().parents[2]
        self._installed = (*installed_directories(), own / "avalanche", own / "runtime")

    def find_spec(
        self, fullname: str, path: object = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        for finder in tuple(sys.meta_path):
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is None:
                continue
            loader = spec.loader
            if type(loader) is SourceFileLoader and not self._is_installed(loader.path):
                spec.loader = ProjectSourceLoader(fullname, loader.path)
                spec.cached = None
            return spec
        return None

    def _is_installed(self, file: str) -> bool:
        source = Path(file)
        return not _INSTALLED_NAMES.isdisjoint(source.parts) or any(
            source.is_relative_to(directory) for directory in self._installed
        )


def load_project_source() -> None:
    """From now on, this process imports project modules from their source."""
    if not any(isinstance(finder, _ProjectSourceFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _ProjectSourceFinder())


def import_source_file(module_name: str, path: Path) -> ModuleType:
    """Import one file that is not part of a package, under the given name."""
    spec = spec_from_file_location(
        module_name, path, loader=ProjectSourceLoader(module_name, str(path))
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load workflow module: {path.name}")
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
