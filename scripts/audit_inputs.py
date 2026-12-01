"""Refresh exact public advisory coordinates without sending private project content."""
import argparse
import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    wheels = json.loads((ROOT/"packaging/dependency-provenance.json").read_bytes())["wheels"]
    browser = json.loads((ROOT/"frontend/vendor/PROVENANCE.json").read_bytes())
    inputs = [(p["name"],p["version"],"PyPI") for p in wheels]
    inputs += [(p["package"],p["version"],"npm") for p in browser]
    inputs += [(k["name"],k["tag_lock_version"],"npm") for p in browser for k in p.get("browser_bundle_dependencies",[])]
    requests = [{"package":{"name":n,"ecosystem":e},"version":v} for n,v,e in inputs]
    payload = urllib.request.Request("https://api.osv.dev/v1/querybatch",
        data=json.dumps({"queries":requests}).encode(),headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(payload,timeout=30) as handle:
        response = json.load(handle)["results"]
    if len(response)!=len(inputs):
        raise ValueError("Incomplete advisory response")
    matches = [{"name":n,"version":v,"ecosystem":e,"ids":sorted(x["id"] for x in row.get("vulns",[]))}
               for (n,v,e),row in zip(inputs,response)]
    with args.report.open("x",encoding="utf-8",newline="\n") as handle:
        handle.write(json.dumps(matches,indent=2)+"\n")
    print("Advisory coordinates checked",len(matches),"coordinates with matches",sum(bool(x["ids"]) for x in matches))
    return int(any(x["ids"] for x in matches))


if __name__=="__main__":
    raise SystemExit(main())
