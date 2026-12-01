"""Reject prohibited dashes in project-authored UTF-8 and UTF-16 text."""

import codecs
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROTECTED_FILES = {
    "LICENSE": "Canonical Apache licence",
    "frontend/vendor/dompurify-3.5.0.min.js": "Original upstream bundle",
    "frontend/vendor/markdown-it-14.3.3.min.js": "Original upstream bundle",
    # Add exact paths of fixtures whose purpose requires prohibited punctuation.
}
UPSTREAM_LICENSE = re.compile(r"frontend/vendor/[^/]+-LICENSE\.txt")


def dash_pattern(number, name):
    hexadecimal = f"{number:x}"
    return re.compile(
        rf"{chr(number)}|&{name[-1].lower()}dash;|&#(?:0*{number}(?![0-9])|x0*{hexadecimal}(?![0-9a-f]));?"
        rf"|\\u(?:{hexadecimal}|\{{0*{hexadecimal}\}})|\\U0000{hexadecimal}"
        rf"|\\N\{{{name} DASH\}}|\\0*{hexadecimal}(?![0-9a-f])"
        rf"|\b(?:chr|String\.fromCharCode|String\.fromCodePoint)\s*\(\s*(?:{number}|0x0*{hexadecimal})\s*\)",
        re.IGNORECASE,
    )


DASHES = [(number, dash_pattern(number, name)) for number, name in ((0x2013, "EN"), (0x2014, "EM"))]


def read_text(data):
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def main():
    paths = subprocess.check_output(
        ["git", "-c", "core.excludesFile=", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
    ).decode("utf-8").split("\0")
    failed = False
    for name in sorted(set(paths) - {""}):
        if name in PROTECTED_FILES or UPSTREAM_LICENSE.fullmatch(name):
            continue
        path = ROOT / name
        if not path.is_file() or path.is_symlink():
            continue
        text = read_text(path.read_bytes())
        if text is None:
            continue
        for number, pattern in DASHES:
            for match in pattern.finditer(text):
                line = 1 + text.count("\n", 0, match.start())
                spelling = "literal" if match.group() == chr(number) else match.group()
                print(f"{name}:{line}: prohibited U+{number:04X} ({spelling})")
                failed = True
    if not failed:
        print("Typography check passed.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
