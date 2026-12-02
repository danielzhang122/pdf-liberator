import subprocess
from pathlib import Path

from conftest import fast_config
from doc_capture_harness.pdf_output import output_paths
from doc_capture_harness.state import RunPaths
from doc_capture_harness import urls
from doc_capture_harness.urls import is_pdf_link, is_url, print_to_pdf, url_stem
from doc_capture_harness.viewers.profiles import PROFILES


def test_is_url():
    assert is_url("https://x.com/a.pdf") is True
    assert is_url("http://x") is True
    assert is_url("C:\\a.pdf") is False
    assert is_url("ftp://x") is False
    assert is_url("") is False
    assert is_url(None) is False
    assert is_url(Path("https/x.pdf")) is False


def test_url_stem():
    assert url_stem("https://ex.com/docs/My%20File.pdf") == "My_File"
    assert url_stem("https://ex.com/") == "ex.com"
    long_stem = url_stem("https://ex.com/" + "a" * 200 + ".pdf")
    assert 0 < len(long_stem) <= 80


def test_browser_profile_keys():
    prof = PROFILES["browser"]
    assert prof["keys"]["next_page"] == "{RIGHT}"
    assert prof["keys"]["prev_page"] == "{LEFT}"
    assert prof["keys"]["alt_next_page"] == ["{PGDN}"]
    assert prof["window_class_re"] == "^Chrome_WidgetWin_1$"
    assert "^\\" in prof["prepare_keys"]
    assert prof["focus_pane_by_click"] is True
    assert prof["page_indicator"] == {"enabled": False}
    from doc_capture_harness.config import build_config
    cfg = build_config({"viewer": {"profile": "browser"}})
    assert cfg.viewer.page_indicator.enabled is False
    assert cfg.viewer.focus_pane_by_click is True


def test_output_path_for_web_document(tmp_path):
    cfg = fast_config(tmp_path / "sample document.pdf")
    paths = RunPaths(tmp_path / "r")
    doc = {"url": "https://ex.com/r.pdf", "path": "https://ex.com/r.pdf"}
    outs = output_paths(cfg, paths, doc)
    assert len(outs) == 1
    assert outs[0].name.endswith("r.ocr.pdf")


class _Done:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def test_is_pdf_link_by_suffix_makes_no_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("curl should not run")
    monkeypatch.setattr(urls.subprocess, "run", boom)
    assert is_pdf_link("https://ex.com/Doc.PDF?x=1") is True


def test_is_pdf_link_by_content_type(monkeypatch):
    monkeypatch.setattr(urls.subprocess, "run", lambda *a, **k: _Done(
        "HTTP/1.1 302 Found\r\ncontent-type: text/html\r\n\r\nHTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"))
    assert is_pdf_link("https://ex.com/download?id=3") is True


def test_is_pdf_link_html_is_false(monkeypatch):
    monkeypatch.setattr(urls.subprocess, "run", lambda *a, **k: _Done(
        "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"))
    assert is_pdf_link("https://ex.com/page") is False


def test_is_pdf_link_curl_missing_is_false(monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError("curl.exe")
    monkeypatch.setattr(urls.subprocess, "run", missing)
    assert is_pdf_link("https://ex.com/page") is False


def test_print_to_pdf_raises_when_no_file(monkeypatch, tmp_path):
    monkeypatch.setattr(urls.subprocess, "run", lambda *a, **k: _Done())
    try:
        print_to_pdf("chrome.exe", "https://ex.com/p", tmp_path / "out.pdf")
    except RuntimeError as e:
        assert "printing https://ex.com/p to PDF failed" in str(e)
    else:
        raise AssertionError("expected RuntimeError")


def test_print_to_pdf_returns_out(monkeypatch, tmp_path):
    out = tmp_path / "out.pdf"
    def fake_run(args, **k):
        assert any(a.startswith("--print-to-pdf=") for a in args)
        out.write_bytes(b"%PDF-1.4 fake")
        return _Done()
    monkeypatch.setattr(urls.subprocess, "run", fake_run)
    assert print_to_pdf("chrome.exe", "https://ex.com/p", out) == out


def _print_error(monkeypatch, tmp_path, fake_run):
    monkeypatch.setattr(urls.subprocess, "run", fake_run)
    try:
        print_to_pdf("msedge.exe", "https://ex.com/p", tmp_path / "out.pdf", timeout=5)
    except RuntimeError as e:
        return str(e)
    raise AssertionError("expected RuntimeError")


def test_print_to_pdf_no_file_names_live_and_browser_output(monkeypatch, tmp_path):
    msg = _print_error(monkeypatch, tmp_path, lambda *a, **k: _Done(stderr="ERROR: net::ERR_ACCESS_DENIED\n",
                                                                     returncode=1))
    assert "--live" in msg and "no file" in msg
    assert "exit code 1" in msg and "ERR_ACCESS_DENIED" in msg


def test_print_to_pdf_empty_file_names_live(monkeypatch, tmp_path):
    def fake_run(args, **k):
        (tmp_path / "out.pdf").write_bytes(b"")
        return _Done()
    msg = _print_error(monkeypatch, tmp_path, fake_run)
    assert "--live" in msg and "empty file" in msg


def test_print_to_pdf_timeout_names_live(monkeypatch, tmp_path):
    def fake_run(args, **k):
        raise subprocess.TimeoutExpired(args, k.get("timeout"))
    msg = _print_error(monkeypatch, tmp_path, fake_run)
    assert "--live" in msg and "within 5 s" in msg


def test_unprintable_link_falls_back_to_live(monkeypatch, tmp_path):
    from doc_capture_harness import runner
    url = "https://ex.com/viewer"
    cfg = fast_config(tmp_path / "unused.pdf")
    cfg.document.path = url
    cfg.viewer.executable = "msedge.exe"
    monkeypatch.setattr(runner, "is_pdf_link", lambda u: False)
    def fail(*a, **k):
        raise RuntimeError(urls.PRINT_HINT + " (test)")
    monkeypatch.setattr(runner, "print_to_pdf", fail)
    h = runner.Harness(cfg, tmp_path / "run", lambda *a: None, lambda a: None, skip_ocr=True)
    assert h._prepare_document() == url
    assert cfg.document.live is True
    errors = h.manifest.data["events"]["errors"]
    assert errors and errors[0]["type"] == "web_print_failed" and "--live" in errors[0]["detail"]
