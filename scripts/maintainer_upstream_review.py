"""Record upstream release and advisory signals for human review."""

import argparse
import hashlib
import json
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin


PYTHON_WINDOWS = "https://www.python.org/downloads/windows/"
OPENSSL_ADVISORIES = "https://openssl-library.org/news/secadv/"
OLLAMA_RELEASES = "https://api.github.com/repos/ollama/ollama/releases?per_page=12"
AMD64_ZIP = re.compile(r'https://www\.python\.org/ftp/python/[0-9.]+/python-([0-9.]+)-embed-amd64\.zip')


def get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Local-AI-Workbench-maintainer-review"})
    with urllib.request.urlopen(request, timeout=25) as response:
        return response.read(4 * 1024 * 1024 + 1)


def body(url):
    data = get(url)
    if not data or len(data) > 4 * 1024 * 1024:
        raise ValueError(f"Unexpected upstream response size for {url}")
    return data


def python_releases(pin):
    releases = {match[1]: match[0] for match in AMD64_ZIP.finditer(body(PYTHON_WINDOWS).decode())}
    if not releases:
        raise ValueError("The Python Windows index listed no stable AMD64 embeddable ZIPs")
    versions = sorted(releases, key=lambda item: tuple(map(int, item.split('.'))), reverse=True)
    series = '.'.join(pin.split('.')[:2]) + '.'
    return {
        "index": PYTHON_WINDOWS,
        "current_pin": pin,
        "latest_on_pinned_series": next((releases[v] for v in versions if v.startswith(series)), None),
        "newest_stable_embeddable_packages": [releases[v] for v in versions[:8]],
    }


def openssl_advisories():
    index = body(OPENSSL_ADVISORIES).decode()
    links = {urljoin(OPENSSL_ADVISORIES, link) for link in re.findall(r'href=[\"\']([^\"\']+)', index)}
    advisories = sorted((link for link in links if re.fullmatch(
        re.escape(OPENSSL_ADVISORIES) + r'\d{8}(?:[a-z0-9-]+)?\.txt', link
    )), reverse=True)
    if not advisories:
        raise ValueError("The OpenSSL index listed no text advisories")
    latest = body(advisories[0])
    return {
        "index": OPENSSL_ADVISORIES,
        "recent_urls": advisories[:8],
        "latest_text_sha256": hashlib.sha256(latest).hexdigest(),
        "latest_advisory_ids": sorted({match.decode() for match in re.findall(rb'CVE-\d{4}-\d+', latest)}),
    }


def ollama_releases():
    releases = json.loads(body(OLLAMA_RELEASES))
    windows = [
        {"tag": release["tag_name"], "published_at": release["published_at"], "url": release["html_url"]}
        for release in releases if not release["draft"] and not release["prerelease"]
        and any(asset["name"] in {"OllamaSetup.exe", "ollama-windows-amd64.zip"} for asset in release["assets"])
    ]
    if not windows:
        raise ValueError("No stable Ollama Windows release appeared in the upstream release window")
    return windows[:5]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    pin = json.loads(Path("packaging/dependency-provenance.json").read_bytes())["python"]
    report = {"observed_at": datetime.now(timezone.utc).isoformat(), "observations": {}, "errors": {}}
    for name, fetch in (
        ("cpython_windows", lambda: python_releases(pin)),
        ("openssl_advisories", openssl_advisories), ("ollama_windows", ollama_releases),
    ):
        try:
            report["observations"][name] = fetch()
        except (OSError, ValueError, KeyError, TypeError) as error:
            report["errors"][name] = str(error)
    with args.report.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
