"""Load the user-replaceable tray library from its bundle-owned location."""
import importlib
import importlib.util
import os
import stat
import sys

from app.runtime_paths import is_frozen, resource_root


def load_package(bundle_root):
    packages = bundle_root / "replaceable"
    package = packages / "pystray"
    source = package / "__init__.py"
    for path in (packages, package, *package.rglob("*")):
        attributes = path.lstat()
        if stat.S_ISLNK(attributes.st_mode) or getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ImportError("The replaceable tray package must be inside the bundle without junctions or symlinks")
    if not source.is_file() or "pystray" in sys.modules:
        raise ImportError("The replaceable tray package is missing or already loaded")
    spec = importlib.util.spec_from_file_location("pystray", source, submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    old_backend = os.environ.get("PYSTRAY_BACKEND")
    old_bytecode = sys.dont_write_bytecode
    os.environ["PYSTRAY_BACKEND"] = "win32"
    sys.dont_write_bytecode = True
    sys.modules["pystray"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        for name in tuple(sys.modules):
            if name == "pystray" or name.startswith("pystray."):
                del sys.modules[name]
        raise
    finally:
        sys.dont_write_bytecode = old_bytecode
        if old_backend is None:
            os.environ.pop("PYSTRAY_BACKEND", None)
        else:
            os.environ["PYSTRAY_BACKEND"] = old_backend
    return module


def tray_library():
    return load_package(resource_root()) if is_frozen() else importlib.import_module("pystray")
