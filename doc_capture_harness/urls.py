"""Web documents: a run target can be an http(s) link instead of a file."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath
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


def is_pdf_link(url: str) -> bool:
    """True if the link points at a PDF: by its .pdf path, else by the server's Content-Type."""
    if PurePosixPath(unquote(urlparse(url.strip()).path)).suffix.lower() == ".pdf":
        return True
    # shortcut: curl.exe ships with Windows 10+; Python's urllib fails cert checks on some PCs
    try:
        r = subprocess.run(["curl.exe", "-sIL", "--max-time", "15", "-A", "Mozilla/5.0", url],
                           capture_output=True, text=True, timeout=20)
        lines = [ln for ln in r.stdout.splitlines() if ln.lower().startswith("content-type:")]
        return bool(lines) and "application/pdf" in lines[-1].lower()
    except Exception:
        return False


PRINT_HINT = "Could not print this page to PDF. Sign in first if it needs a login, then retry with --live."


def print_to_pdf(exe: str, url: str, out: Path, timeout: float = 120) -> Path:
    """A web page has no pages, so the browser prints it to a real paginated PDF that is then captured page by page."""
    out = Path(out)
    if out.exists():
        out.unlink()
    try:
        r = subprocess.run([exe, "--headless", "--disable-gpu", "--no-pdf-header-footer",
                            f"--print-to-pdf={out}", url],
                           capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{PRINT_HINT} (the browser did not finish printing {url} within {timeout:g} s)") from None
    if not out.exists() or out.stat().st_size == 0:
        why = "an empty file" if out.exists() else "no file"
        tail = " | ".join(ln.strip() for ln in ((r.stderr or "") + (r.stdout or "")).splitlines() if ln.strip())
        raise RuntimeError(f"{PRINT_HINT} (printing {url} to PDF failed: {why}; browser exit code {r.returncode}"
                           + (f"; output: {tail[-300:]}" if tail else "") + ")")
    return out
