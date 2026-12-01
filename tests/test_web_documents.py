from pathlib import Path

from conftest import fast_config
from doc_capture_harness.pdf_output import output_paths
from doc_capture_harness.state import RunPaths
from doc_capture_harness.urls import is_url, url_stem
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
    assert prof["keys"]["next_page"] == "{PGDN}"
    assert prof["keys"]["prev_page"] == "{PGUP}"
    assert prof["window_class_re"] == "^Chrome_WidgetWin_1$"
    assert prof["prepare_keys"] == ["^0", "^-", "^-", "^{HOME}"]
    assert prof["prepare_keys"][-1] == "^{HOME}"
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
