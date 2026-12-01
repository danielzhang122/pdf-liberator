"""Web documents: a run target can be an http(s) link instead of a file."""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse


def is_url(s) -> bool:
    """True for an http(s) link (the caller must pass the raw string, not a Path)."""
    if not isinstance(s, str):
        return False
    p = urlparse(s.strip())
    return p.scheme.lower() in ("http", "https") and bool(p.netloc)


def url_stem(url: str) -> str:
    """Safe file-name stem for a link: last path part without extension, else the host."""
    p = urlparse(url.strip())
    name = PurePosixPath(unquote(p.path)).stem or p.netloc
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return name[:80] or "web-document"
