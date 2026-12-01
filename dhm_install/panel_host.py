"""Load the repository's existing panels without running a Hermes Discord client."""
from __future__ import annotations

from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

from .discord import SetupError


def load_panels(bot, service, home: Path):
    # The source tree is installed as a package by the Hermes plugin loader,
    # but the stand-alone CLI can run from a clone with any directory name.
    package = "_dhm_standalone_source"
    if package not in sys.modules:
        root = Path(__file__).resolve().parents[1]
        spec = spec_from_file_location(package, root / "__init__.py", submodule_search_locations=[str(root)])
        if spec is None or spec.loader is None:
            raise SetupError("Cannot load the standalone panel source")
        module = module_from_spec(spec)
        sys.modules[package] = module
        # Keep the one real installer transport and SetupError class. The
        # Hermes plugin's relative imports resolve through the same modules.
        installer = ("dhm_install", "dhm_install.cli", "dhm_install.discord", "dhm_install.provision", "dhm_install.state")
        aliases = {f"{package}.{name}": import_module(name) for name in installer}
        sys.modules.update(aliases)
        try:
            spec.loader.exec_module(module)
        except ImportError:
            sys.modules.pop(package, None)
            for name in aliases:
                sys.modules.pop(name, None)
            raise SetupError("Native panel dependencies are unavailable") from None
    try:
        runtime = import_module(f"{package}.dhm_panels.standalone")
        return runtime.build(bot, service, home)
    except ImportError:
        raise SetupError("Native panel dependencies are unavailable") from None
