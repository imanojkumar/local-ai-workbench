"""Canonical product version and order-preserving Windows resource version."""
import json
import re
import sys
from pathlib import Path

VERSION = "1.0.0-rc.3"
VERSION_PATTERN = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-(beta|rc)\.([1-9][0-9]*))?")


def release_version(version):
    match = VERSION_PATTERN.fullmatch(version)
    if match is None:
        raise ValueError("Expected a stable, beta or RC product version")
    major, minor, patch = map(int, match.group(1, 2, 3))
    channel, serial = match.group(4, 5)
    if max(major, minor, patch) > 65535 or (serial and int(serial) > 9999):
        raise ValueError("Product version is outside Windows resource bounds")
    build = 65535 if channel is None else {"beta": 0, "rc": 10000}[channel] + int(serial)
    return channel or "stable", (major, minor, patch, build)


CHANNEL, WINDOWS_VERSION = release_version(VERSION)
if getattr(sys, "frozen", False):
    identity = Path(sys._MEIPASS) / "build-info" / "build-identity.json"
    BUILD_ID = json.loads(identity.read_text(encoding="utf-8"))["build_id"]
else:
    BUILD_ID = "source"
