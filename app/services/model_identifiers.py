"""Validate model references before using them in URLs or pull requests."""

import re


_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}\Z")
_NAMESPACE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,79}\Z")
_HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?::[0-9]{1,5})?\Z")


def model_identity(value, *, allow_registry=True):
    """Return a comparable (host, namespace, model, tag) without URL decoding.

    Encoded separators, schemes, empty/dot segments and extra path components
    are deliberately rejected, rather than normalized into another reference.
    """
    if not isinstance(value, str) or not value or len(value) > 594:
        raise ValueError("Invalid model identifier")
    parts = value.split("/")
    if len(parts) not in ((1, 2, 3) if allow_registry else (1, 2)):
        raise ValueError("Invalid model identifier")
    model_tag = parts[-1].split(":")
    if len(model_tag) > 2:
        raise ValueError("Invalid model identifier")
    model = model_tag[0]
    tag = model_tag[1] if len(model_tag) == 2 else "latest"
    namespace = parts[-2] if len(parts) >= 2 else "library"
    host = parts[0] if len(parts) == 3 else "registry.ollama.ai"
    if not _PART.fullmatch(model) or not _PART.fullmatch(tag) or not _NAMESPACE.fullmatch(namespace):
        raise ValueError("Invalid model identifier")
    if not _HOST.fullmatch(host) or len(host) > 350:
        raise ValueError("Invalid model identifier")
    hostname, separator, port = host.partition(":")
    if any(not label or label in {".", ".."} for label in hostname.split(".")):
        raise ValueError("Invalid model identifier")
    if separator and not 0 < int(port) <= 65535:
        raise ValueError("Invalid model identifier")
    return host.lower(), namespace.lower(), model.lower(), tag


def validate_model_identifier(value, *, allow_registry=False):
    model_identity(value, allow_registry=allow_registry)
    return value


def local_model_identity(value, *, official_registry=False):
    identity = model_identity(value)
    tag = identity[-1].casefold()
    if tag in {"local", "cloud"} or tag.endswith("-cloud"):
        raise ValueError("Choose an installed local model with an ordinary tag.")
    if official_registry and identity[0] != "registry.ollama.ai":
        raise ValueError("Public model downloads use the Ollama registry.")
    return identity
