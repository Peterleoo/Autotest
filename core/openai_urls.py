"""Normalize OpenAI-compatible API URLs without changing gateway prefixes."""
from urllib.parse import urlsplit, urlunsplit


def openai_base_url(url: str) -> str:
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def models_url(url: str) -> str:
    parts = urlsplit(openai_base_url(url))
    path = parts.path.rstrip("/")
    if not path.endswith("/v1") and "/v1/" not in path + "/":
        path += "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path + "/models", parts.query, parts.fragment))
