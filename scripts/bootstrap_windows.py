"""Materialize verified Windows build inputs in a new private scratch directory."""
import argparse
import hashlib
import json
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def acquire(record, directory):
    location = urllib.parse.urlsplit(record["url"])
    if location.scheme != "https" or location.hostname not in {"www.python.org", "files.pythonhosted.org"}:
        raise ValueError("Unapproved tool input source")
    with urllib.request.urlopen(record["url"], timeout=90) as response:
        if urllib.parse.urlsplit(response.url).hostname != location.hostname:
            raise ValueError("Tool input redirected off the expected upstream host")
        contents = response.read()
    if hashlib.sha256(contents).hexdigest() != record["sha256"]:
        raise ValueError("Tool input hash did not match")
    path = directory / Path(location.path).name
    with path.open("xb") as file:
        file.write(contents)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New empty scratch directory outside the checkout")
    args = parser.parse_args()
    scratch = args.output.resolve()
    if scratch.is_relative_to(ROOT):
        parser.error("Choose a scratch directory outside the checkout")
    scratch.mkdir(parents=True)
    spec = json.loads((ROOT / "packaging/dependency-provenance.json").read_bytes())
    tools = scratch/"python"
    wheelhouse = scratch/"wheels"
    wheelhouse.mkdir()
    with zipfile.ZipFile(acquire(spec["python_distribution"],scratch)) as package:
        package.extractall(tools)
    inputs = [(w["name"], acquire(w,wheelhouse)) for w in spec["wheels"]]
    pip_archive = next(path for name,path in inputs if name=="pip")
    with zipfile.ZipFile(pip_archive) as package:
        package.extractall(tools/"bootstrap")
    series = spec["python"].split(".")
    stem = "python" + series[0] + series[1]
    basis = f"{stem}.zip\n.\n"
    pth = tools / (stem + "._pth")
    pth.write_text(basis+"bootstrap\nimport site\n",encoding="ascii")
    python = tools/"python.exe"
    subprocess.run([str(python),"-B","-m","pip","--isolated","--disable-pip-version-check","install","--target",
                    str(tools/"site-packages"),"--no-index","--only-binary=:all:","--find-links",str(wheelhouse),
                    "--require-hashes","-r",str(ROOT/"packaging/requirements-win-x64.lock")],check=True)
    pth.write_text(basis+"site-packages\nimport site\n",encoding="ascii")
    subprocess.run([str(python),"-B","-m","pip","--disable-pip-version-check","check"],check=True)
    print(python)


if __name__ == "__main__":
    main()
