"""Per-user first-run settings, path checks, and Ollama installation discovery."""

import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from app.runtime_paths import application_dir, user_data_dir


OLLAMA_UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{44E83376-CE68-45EB-8FC1-393500EB558C}_is1"


def load_settings(*, strict=False):
    try:
        data = json.loads((user_data_dir() / "setup.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise ValueError("Unknown setup settings format")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise ValueError("Workbench could not read the existing configuration. Preserve it and check the Quick Start.")
        return {}


def save_settings(changes):
    data = {**load_settings(strict=True), **changes, "schema": 1}
    target = user_data_dir() / "setup.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
        except BaseException:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return data


def local_endpoint(value):
    match = re.fullmatch(r"http://(localhost|127\.0\.0\.1|\[::1\]):([1-9][0-9]{0,4})/?",
                         value.strip(), re.IGNORECASE | re.ASCII) if isinstance(value, str) else None
    if not match or int(match[2]) > 65535:
        raise ValueError("Enter a loopback Ollama API address such as http://127.0.0.1:11434.")
    host = "[::1]" if match[1] == "[::1]" else "127.0.0.1"
    return f"http://{host}:{match[2]}"


def installation_records():
    """Return registered install folders even if they are currently inaccessible."""
    if os.name != "nt":
        return []
    import winreg

    locations = []
    views = (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY)
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in views:
            try:
                with winreg.OpenKey(root, OLLAMA_UNINSTALL, 0, winreg.KEY_READ | view) as key:
                    location = None
                    for name in ("InstallLocation", "Inno Setup: App Path"):
                        try:
                            value, _ = winreg.QueryValueEx(key, name)
                            if isinstance(value, str) and Path(value).is_absolute():
                                location = Path(value)
                                break
                        except FileNotFoundError:
                            continue
                    locations.append(location)
            except FileNotFoundError:
                continue
            except OSError:
                locations.append(None)
    return locations


def inherited_model_path():
    value = os.getenv("OLLAMA_MODELS", "").strip()
    if value:
        return value
    if os.name == "nt":
        import winreg

        for root, key_path in (
            (winreg.HKEY_CURRENT_USER, "Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        ):
            try:
                with winreg.OpenKey(root, key_path) as key:
                    value, _ = winreg.QueryValueEx(key, "OLLAMA_MODELS")
                if isinstance(value, str) and value.strip():
                    return os.path.expandvars(value.strip())
            except OSError:
                continue
    return None


def proposed_model_path():
    return r"C:\Ollama\OllamaModels"


def _windows_drive_type(anchor):
    if os.name == "nt":
        import ctypes

        return ctypes.windll.kernel32.GetDriveTypeW(str(anchor))
    return None


def ensure_plain_path(path):
    drive_type = _windows_drive_type(path.anchor)
    if drive_type in {0, 1}:
        raise ValueError("The selected drive is unavailable.")
    if drive_type not in {None, 2, 3}:
        raise ValueError("Choose a fixed or removable local drive.")
    for entry in (*reversed(path.parents), path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Choose a path without symbolic links or Windows reparse points.")
    return drive_type


def _local_location(value):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("Enter an absolute path on a local drive.")
    if value != value.strip():
        raise ValueError("Enter a path without leading or trailing whitespace.")
    if os.name == "nt" and (
        not re.match(r"^[A-Za-z]:[\\/]", value)
        or any(character in value[2:] for character in '<>:"|?*')
        or any(ord(character) < 32 for character in value)
        or any(piece.endswith((".", " ")) or re.fullmatch(
            r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", piece.split(".")[0].upper(),
        ) for piece in re.split(r"[\\/]", value[3:]))
    ):
        raise ValueError("Enter an absolute path on a local drive.")
    path = Path(value)
    if not path.is_absolute() or path == Path(path.anchor):
        raise ValueError("Choose a folder or file inside a local drive.")
    try:
        drive_type = ensure_plain_path(path)
        resolved = path.resolve()
    except (OSError, RuntimeError):
        raise ValueError("Windows could not resolve the selected path.") from None
    if os.name == "nt" and str(path).casefold() != str(resolved).casefold():
        raise ValueError("Choose a canonical path on a local drive.")
    return resolved, drive_type


def local_path(value):
    return _local_location(value)[0]


def _model_location(value):
    path, drive_type = _local_location(value)
    for protected in (application_dir().resolve(), user_data_dir().resolve()):
        if path.is_relative_to(protected) or protected.is_relative_to(path):
            raise ValueError("Choose a model folder outside the Workbench installation and settings folders.")
    if path.is_file():
        raise ValueError("Choose a model folder, rather than a file.")
    return path, drive_type


def writable_ancestor(path):
    for directory in (path, *path.parents):
        if directory.is_dir():
            return directory
        if directory.exists():
            break
    raise ValueError("The selected drive or parent folder is unavailable.")


def inspect_storage(value, *, probe=False):
    path, drive_type = _model_location(value)
    try:
        directory = writable_ancestor(path)
        space = shutil.disk_usage(directory)
        if probe:
            # Only run a real write check on explicit review confirmation.
            with tempfile.TemporaryFile(dir=directory):
                pass
    except OSError:
        raise ValueError("Windows could not access the model drive or validate write permission.") from None
    return {
        "path": str(path), "volume": path.anchor, "free_bytes": space.free,
        "capacity_bytes": space.total, "exists": path.is_dir(),
        "write_checked": probe, "removable": drive_type == 2,
    }
