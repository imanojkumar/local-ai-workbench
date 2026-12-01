"""Verify a reviewed local export or ZIP and emit redacted findings as JSON."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

TEXT_LIMIT = 2 * 1024 * 1024
PRIVATE_PATH = re.compile(
    r"(^|/)(?:\.build|\.git|\.venv|dist|__pycache__|browser-profile|model-store|"
    r"docs/architecture|docs/public-distribution|profiles\.ini|cookies\.sqlite|places\.sqlite|"
    r"logins\.json|sessionstore(?:-backups)?|storage/default)(?:/|$)|"
    r"(?:^|/)\.env(?!\.example$)|\.(?:log|gguf|safetensors|pem|pfx|key)$", re.I
)
WINDOWS_DEVICE = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)")
PATTERNS = {
    "private-key": re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "provider-token": re.compile(rb"(?:ghp_|github_pat_|sk-proj-|xox[baprs]-)[A-Za-z0-9_-]{20,}"),
    "credentials-in-url": re.compile(rb"https?://[^\s/:@]+:[^\s/@]+@"),
    "workstation-path": re.compile(rb"(?i)[a-z]:[\\/](?:Users[\\/]|Ollama_AI_Workbench|OllamaModels)"),
    "browser-profile": re.compile(rb"(?i)AppData[\\/](?:Roaming[\\/]Mozilla|Local[\\/]Google)"),
    "private-contact": re.compile(rb"\b[A-Za-z0-9_.+-]+@(?!users\.noreply\.github\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}


def safe_name(name):
    parts = PurePosixPath(name).parts
    return bool(parts and parts[0] != "/" and PurePosixPath(name).as_posix() == name
                and all(part not in {".", ".."} and not part.endswith((".", " "))
                        and not WINDOWS_DEVICE.match(part)
                        and not re.search(r'[<>:"|?*\\\x00-\x1f]', part) for part in parts))


def link_like(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class PublicationReview:
    def __init__(self, allowlist):
        if (not isinstance(allowlist, dict) or not allowlist
                or any(not safe_name(name) or not isinstance(digest, str)
                       or not re.fullmatch(r"[0-9a-f]{64}", digest) for name, digest in allowlist.items())):
            raise ValueError("Use a nonempty mapping of relative paths to lowercase SHA-256 values.")
        folded = {name.casefold() for name in allowlist}
        if len(folded) != len(allowlist):
            raise ValueError("Allowlist paths collide on a Windows filesystem.")
        self.allowlist = allowlist
        self.findings = set()
        self.seen = set()

    def flag(self, category, name):
        # Unreviewed names can themselves contain personal or secret data.
        label = name if name in self.allowlist else "path-sha256:" + hashlib.sha256(name.encode()).hexdigest()
        self.findings.add((category, label))

    def name_ok(self, name, *, historical=False):
        if not safe_name(name) or PRIVATE_PATH.search(name):
            self.flag("private-or-invalid-path", name)
            return False
        if name not in self.allowlist:
            self.flag("unexpected-historical-path" if historical else "unexpected-path", name)
            return False
        return True

    def scan_bytes(self, name, data):
        for category, pattern in PATTERNS.items():
            if pattern.search(data):
                self.flag(category, name)

    def read_file(self, name, stream, size):
        self.seen.add(name)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != self.allowlist[name]:
            self.flag("digest-mismatch", name)
        if size <= TEXT_LIMIT:
            stream.seek(0)
            self.scan_bytes(name, stream.read(TEXT_LIMIT))
        else:
            self.flag("manual-large-file-review", name)

    def directory(self, root):
        if link_like(root):
            raise ValueError("Choose a regular export directory.")
        for base, dirs, files in os.walk(root, followlinks=False):
            folder = Path(base)
            for d in list(dirs):
                entry = folder / d
                name = entry.relative_to(root).as_posix()
                if link_like(entry) or (d == ".git" and folder != root) or PRIVATE_PATH.search(name):
                    if d != ".git" or folder != root or link_like(entry):
                        self.flag("unsafe-directory", name)
                    dirs.remove(d)
            for f in files:
                path = folder / f
                if path == root / ".git":
                    continue
                name = path.relative_to(root).as_posix()
                if self.name_ok(name):
                    if link_like(path) or not stat.S_ISREG(path.lstat().st_mode):
                        self.flag("non-regular-file", name)
                    else:
                        with path.open("rb") as stream:
                            self.read_file(name, stream, path.stat().st_size)

    def archive(self, path):
        with zipfile.ZipFile(path) as bundle:
            names = set()
            for entry in bundle.infolist():
                name = entry.filename.rstrip("/")
                folded = name.casefold()
                if folded in names:
                    self.flag("duplicate-archive-name", name)
                names.add(folded)
                if entry.is_dir():
                    if not safe_name(name) or PRIVATE_PATH.search(name):
                        self.flag("private-or-invalid-path", name)
                    continue
                if not self.name_ok(name):
                    continue
                if stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1:
                    self.flag("non-regular-or-encrypted-archive-entry", name)
                    continue
                if entry.file_size > 128 * 1024 * 1024:
                    self.flag("oversized-archive-entry", name)
                    continue
                with bundle.open(entry) as stream:
                    self.read_file(name, stream, entry.file_size)

    def history(self, root, public_base):
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", public_base):
            raise ValueError("Pin the verified public base commit SHA.")

        def git(*args):
            return subprocess.check_output(
                ["git", "--no-optional-locks", "-C", str(root), *args], stderr=subprocess.DEVNULL
            )

        git("merge-base", "--is-ancestor", public_base, "HEAD")
        if git("rev-list", "--merges", f"{public_base}..HEAD").strip():
            self.flag("new-merge-ancestry", "git-history")
        for commit in git("rev-list", f"{public_base}..HEAD").decode().splitlines():
            # Report the commit identifier, never its contact or message text.
            self.scan_bytes(commit, git("show", "-s", "--format=%an <%ae>%n%cn <%ce>%n%B", commit))
            for item in git("ls-tree", "-rz", commit).split(b"\0"):
                if not item:
                    continue
                metadata, raw = item.split(b"\t", 1)
                mode, kind, oid = metadata.decode().split()
                name = raw.decode("utf-8", errors="replace")
                if not self.name_ok(name, historical=True):
                    continue
                if kind != "blob" or mode not in {"100644", "100755"}:
                    self.flag("non-regular-historical-file", name)
                    continue
                if int(git("cat-file", "-s", oid)) <= TEXT_LIMIT:
                    self.scan_bytes(name, git("cat-file", "blob", oid))
                else:
                    self.flag("manual-large-historical-file-review", name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("allowlist", type=Path)
    parser.add_argument("candidate", type=Path, help="Staged public directory or portable ZIP")
    parser.add_argument("--public-base", help="Also check newly reachable Git history against this pinned SHA")
    args = parser.parse_args(argv)
    try:
        review = PublicationReview(json.loads(args.allowlist.read_text(encoding="utf-8")))
        if args.candidate.is_dir():
            review.directory(args.candidate)
            if args.public_base:
                review.history(args.candidate, args.public_base)
        elif args.candidate.suffix.lower() == ".zip" and not args.public_base:
            review.archive(args.candidate)
        else:
            raise ValueError("Select a directory or ZIP. Git history checks require a directory.")
        for name in set(review.allowlist) - review.seen:
            review.flag("missing-allowed-path", name)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile):
        print('{"status":"INPUT_ERROR"}', file=sys.stderr)
        return 2
    issues = [{"category": category, "location": location} for category, location in sorted(review.findings)]
    print(json.dumps({"status": "REVIEW" if issues else "PASS", "findings": issues}, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
