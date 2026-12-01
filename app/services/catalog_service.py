import re
from collections import OrderedDict
from urllib.parse import quote
import httpx
from bs4 import BeautifulSoup
from .model_identifiers import validate_model_identifier

BASE = "https://ollama.com"
HEADERS = {"User-Agent": "LocalAIWorkbench/1.1 (+local educational client)"}
_estimates = OrderedDict()


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def estimated_bytes(size):
    match = re.fullmatch(r"(\d{1,9}(?:\.\d{1,4})?)\s*([KMGT])B", size or "", re.I)
    if not match:
        return None
    value = int(float(match[1]) * 1000 ** ("KMGT".index(match[2].upper()) + 1))
    return value if value > 0 else None


def parse_search(html):
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.select('a[href^="/library/"]'):
        href = a.get("href", "").split("?")[0].rstrip("/")
        parts = href.split("/")
        if len(parts) != 3:  # family links only, not nested routes
            continue
        name = parts[-1]
        if not name or name in seen or ":" in name:
            continue
        try:
            validate_model_identifier(name)
        except ValueError:
            continue
        if not a.get_text(strip=True):
            continue
        seen.add(name)
        desc = a.find("p")
        download = a.select_one('[title$=" downloads"], [title$=" download"]')
        match = re.fullmatch(r"([0-9]{1,3}(?:,[0-9]{3}){1,5}|[0-9]{1,18}) downloads?", download["title"]) if download else None
        count = int(match[1].replace(",", "")) if match else None
        age = a.select_one('[title^="Updated "]')
        caps, parameters = [], []
        variants = None
        for span in a.select("span"):
            if span.find(["span", "svg"]):
                continue
            value = _compact(span.get_text(" ", strip=True)).lower()
            if value in {"vision", "tools", "thinking", "embedding", "cloud", "audio"} and "inline-flex" in span.get("class", []):
                caps.append(value)
            if re.fullmatch(r"\d+(?:\.\d+)?[mb]", value) and "inline-flex" in span.get("class", []):
                parameters.append(value)
            tags = re.fullmatch(r"(\d+) tags?", value)
            if tags and span.parent.find("svg", recursive=False):
                variants = int(tags[1])
        out.append({
            "name": name, "description": _compact(desc.get_text(" ", strip=True))[:360] if desc else None,
            "capabilities": list(dict.fromkeys(caps)), "parameters": list(dict.fromkeys(parameters)),
            "downloads": f"{count:,}" if count is not None else None, "downloads_value": count,
            "updated": age["title"].removeprefix("Updated ") if age else None,
            "has_cloud": "cloud" in caps, "variants": variants, "url": f"{BASE}/library/{name}",
        })
    out.sort(key=lambda item: item["downloads_value"] if item["downloads_value"] is not None else -1, reverse=True)
    return out[:40]


async def search_models(query: str, local_only: bool = True):
    """Retain mixed families and filter variants using their own metadata."""
    q = _compact(query)[:100]
    url = f"{BASE}/search?q={quote(q)}" if q else f"{BASE}/search"
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False, headers=HEADERS) as client:
        response = await client.get(url)
        response.raise_for_status()
    return parse_search(response.text)


async def model_detail(name: str):
    validate_model_identifier(name)
    family = name.split(":", 1)[0]
    url = f"{BASE}/library/{name}"
    async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False, headers=HEADERS) as client:
        response = await client.get(url if ":" in name else url + "/tags")
        response.raise_for_status()
    variants = parse_variants(response.text, family, name if ":" in name else None)
    for variant in variants:
        if variant["local"]:
            _estimates[variant["tag"]] = variant
            _estimates.move_to_end(variant["tag"])
            if len(_estimates) > 512:
                _estimates.popitem(last=False)
    return {"name": name, "url": url, "variants": variants,
            "local_variants": [variant for variant in variants if variant["local"]]}


def parse_variants(html, family, exact=None):
    soup = BeautifulSoup(html, "html.parser")
    pattern = re.compile(rf"{re.escape(family)}:[A-Za-z0-9_][A-Za-z0-9_.-]{{0,79}}\Z")
    variants = {}
    for link in soup.select('a[href^="/library/"]'):
        tag = link["href"].removeprefix("/library/")
        if not pattern.fullmatch(tag) or (exact and tag != exact):
            continue
        parts = re.split(r"[·•]", _compact(link.get_text(" ", strip=True)))
        size = parts[1].strip() if len(parts) >= 4 else None
        if not size and tag in variants:
            continue
        context = parts[2].strip().removesuffix(" context window") if size else None
        age = re.search(r"\b\d+\s+(?:minute|hour|day|week|month|year)s? ago\b", parts[-1]) if size else None
        cloud = tag.lower().endswith(("-cloud", ":cloud")) or bool(size and re.fullmatch(r"(?:low|medium|high) usage|-", size, re.I))
        download = estimated_bytes(size) if not cloud else None
        variants[tag] = {
            "tag": tag, "size": size if download else "Unknown", "download_bytes": download,
            "context": context or "Unknown", "input": parts[3].strip() if size else "Unknown",
            "updated": age[0] if age else None, "cloud": cloud, "local": bool(download),
        }
    # Some older tag pages put metadata directly in a paragraph.
    if exact and not variants:
        for paragraph in soup.find_all("p"):
            record = _compact(paragraph.get_text(" ", strip=True))
            match = re.fullmatch(rf"{re.escape(exact)}\s+([\d.]+\s*[KMGT]B)\s*[·•]\s*([^·•]+?) context window\s*[·•]\s*([^·•]+?)\s*[·•]\s*([^·•]+)", record)
            if match and estimated_bytes(match[1]) and not exact.lower().endswith(("-cloud", ":cloud")):
                return [{"tag": exact, "size": match[1], "download_bytes": estimated_bytes(match[1]),
                         "context": match[2], "input": match[3], "updated": match[4], "cloud": False, "local": True}]
    return list(variants.values())
