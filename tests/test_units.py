import itertools

import pytest
from PIL import Image

from doc_capture_harness.config import build_config, StabilityConfig, PromptsConfig, PromptRule
from doc_capture_harness.errors import ConfigError, UserAbort
from doc_capture_harness.estop import EmergencyStopMonitor
from doc_capture_harness.imaging import (changed_fraction, crop_to_page, find_overlap, stitch_vertical,
                                         dhash, hamming, is_all_black)
from doc_capture_harness.inputs import pywinauto_to_pyautogui
from doc_capture_harness.models import DialogInfo, Rect
from doc_capture_harness.prompts import PromptHandler
from doc_capture_harness.stability import wait_for_stable
from fakes import make_page, CANVAS


# ----------------------------------------------------------------- config

def test_unknown_key_rejected(doc):
    with pytest.raises(ConfigError, match="unknown key"):
        build_config({"document": {"path": str(doc), "max_pagez": 3}})


def test_profile_merge_and_override():
    cfg = build_config({"viewer": {"profile": "acrobat", "keys": {"next_page": "{PGDN}"}}})
    assert cfg.viewer.keys.next_page == "{PGDN}"
    assert cfg.viewer.keys.goto_page == "^+n"          # from profile
    assert cfg.viewer.document_pane.class_name == "AVL_AVView"
    assert any(r.name == "javascript-prompt-requires-operator" for r in cfg.prompts.rules)


def test_unknown_prompts_cannot_be_auto_dismissed():
    with pytest.raises(ConfigError):
        build_config({"prompts": {"unknown_action": "click"}})


# ----------------------------------------------------------------- imaging

def _viewport_with_page(page):
    vp = Image.new("RGB", (800, 900), CANVAS)
    vp.paste(page, (100, 60))
    return vp


def test_crop_to_page_finds_page():
    page = make_page(1)
    res = crop_to_page(_viewport_with_page(page), padding=0)
    assert not res.fallback
    l, t, r, b = res.box
    assert abs(l - 100) <= 1 and abs(t - 60) <= 1
    assert abs((r - l) - page.width) <= 2 and abs((b - t) - page.height) <= 2


def test_crop_fallback_when_page_fills_viewport():
    page = make_page(1, 800, 900)
    res = crop_to_page(page)
    assert res.fallback


def test_stitch_reconstructs_tall_page():
    tall = make_page(1, 600, 2000, lines=40)
    vh, step = 700, 450
    slices = [tall.crop((0, y, 600, min(2000, y + vh))) for y in range(0, 2000 - vh + 1, step)]
    slices.append(tall.crop((0, 2000 - vh, 600, 2000)))
    out, matches = stitch_vertical(slices)
    assert all(m.accepted for m in matches)
    assert out.size == tall.size
    assert changed_fraction(out, tall, downscale=1) == 0.0


def test_overlap_rejects_unrelated_slices():
    a = make_page(1, 600, 700)
    b = make_page(9, 600, 700, label="Different")
    b = b.transpose(Image.FLIP_TOP_BOTTOM)
    m = find_overlap(a, b)
    assert not m.accepted or m.mean_diff > 5


def test_dhash_detects_duplicates():
    a, b, c = make_page(1), make_page(1), make_page(2)
    assert hamming(dhash(a), dhash(b)) == 0
    assert hamming(dhash(a), dhash(c)) > 3


def test_all_black():
    assert is_all_black(Image.new("RGB", (100, 100)))
    assert not is_all_black(make_page(1))


def test_key_translation():
    assert pywinauto_to_pyautogui("^+n") == [(["ctrl", "shift"], "n", 1)]
    assert pywinauto_to_pyautogui("{PGDN 3}") == [([], "pagedown", 3)]
    assert pywinauto_to_pyautogui("12{ENTER}") == [([], "1", 1), ([], "2", 1), ([], "enter", 1)]


# ----------------------------------------------------------------- stability

def test_stability_waits_for_render():
    frames = [Image.new("L", (100, 100), v) for v in (0, 50, 100)] + [Image.new("L", (100, 100), 200)] * 10
    it = iter(frames)
    cfg = StabilityConfig(interval_s=0, min_wait_s=0, required_stable_frames=3, timeout_s=5)
    res = wait_for_stable(lambda: next(it), cfg, sleep=lambda s: None)
    assert res.stable and res.frames == 6


def test_stability_times_out_when_animating():
    c = itertools.count()
    cfg = StabilityConfig(interval_s=0, min_wait_s=0, required_stable_frames=3, timeout_s=0.2)
    res = wait_for_stable(lambda: Image.new("L", (50, 50), next(c) * 20 % 255), cfg, sleep=lambda s: None)
    assert not res.stable


def test_stability_respects_busy():
    cfg = StabilityConfig(interval_s=0, min_wait_s=0, required_stable_frames=3, timeout_s=0.2)
    res = wait_for_stable(lambda: Image.new("L", (50, 50), 9), cfg, sleep=lambda s: None, is_busy=lambda: True)
    assert not res.stable and res.busy_seen


# ----------------------------------------------------------------- prompts

class _DlgAdapter:
    def __init__(self, dialogs):
        self.dialogs = dialogs
        self.clicked = []

    def list_dialogs(self, _r):
        return list(self.dialogs)

    def click_dialog_button(self, d, b):
        self.clicked.append((d.title, b))
        self.dialogs.remove(d)
        return True

    def send_dialog_keys(self, d, k):
        return False


def _dlg(title, text, buttons=("OK", "Cancel"), owned=True, h=1):
    return DialogInfo(h, title, "#32770", 1, Rect(0, 0, 100, 100), [text], list(buttons), owned)


def _handler(adapter, rules, answers, obstruction_wait_s=0.0):
    calls = []

    def checkpoint(reason, msg):
        calls.append(reason)
        a = answers.pop(0)
        if a == "abort":
            raise UserAbort(reason)
        if a == "dismiss":
            adapter.dialogs.clear()
            return "retry"
        return a

    cfg = PromptsConfig(rules=[PromptRule(**r) for r in rules], obstruction_wait_s=obstruction_wait_s)
    return PromptHandler(cfg, adapter, checkpoint, EmergencyStopMonitor(None, None)), calls


def test_rule_clicks_known_benign_dialog():
    ad = _DlgAdapter([_dlg("Adobe Acrobat", "Reading untagged document")])
    h, calls = _handler(ad, [{"name": "untagged", "text_re": "untagged", "action": "click", "button": "Cancel"}], [])
    h.handle(None)
    assert ad.clicked == [("Adobe Acrobat", "Cancel")] and calls == []


def test_security_dialog_needs_acknowledgement():
    ad = _DlgAdapter([_dlg("Security Warning", "Allow this document to connect?", ["Allow", "Block"])])
    h, calls = _handler(ad, [{"name": "w", "title_re": "Warning", "action": "click", "button": "Block"}],
                        ["dismiss"])
    h.handle(None)
    assert calls == ["dialog"] and ad.clicked == []


def test_security_dialog_with_explicit_acknowledgement():
    ad = _DlgAdapter([_dlg("Security Warning", "Allow this document to connect?", ["Allow", "Block"])])
    h, calls = _handler(ad, [{"name": "w", "title_re": "Warning", "action": "click", "button": "Block",
                              "acknowledge_security": True}], [])
    h.handle(None)
    assert ad.clicked == [("Security Warning", "Block")]


def test_unknown_dialog_goes_to_manual_and_continue_is_remembered():
    ad = _DlgAdapter([_dlg("Something new", "Hello")])
    h, calls = _handler(ad, [], ["continue"])
    h.handle(None)
    h.handle(None)        # accepted handle is not asked about again
    assert calls == ["dialog"]


def test_obstruction_triggers_checkpoint():
    ad = _DlgAdapter([_dlg("Chat", "new message", owned=False)])
    h, calls = _handler(ad, [], ["dismiss"])
    h.handle(Rect(0, 0, 10, 10))
    assert calls == ["obstruction"]


def test_rule_max_times():
    ad = _DlgAdapter([])
    rule = {"name": "r", "text_re": "nag", "action": "click", "button": "OK", "max_times": 2}
    h, calls = _handler(ad, [rule], ["dismiss"])
    for i in range(3):
        ad.dialogs.append(_dlg("Nag", "nag screen", h=i + 10))
        h.handle(None)
    assert len(ad.clicked) == 2 and calls == ["dialog"]


def test_estop_file(tmp_path):
    stop = tmp_path / "STOP"
    m = EmergencyStopMonitor(None, stop)
    m.check()
    stop.write_text("x")
    from doc_capture_harness.errors import EmergencyStop
    with pytest.raises(EmergencyStop):
        m.check()


def test_example_config_is_valid():
    from pathlib import Path
    from doc_capture_harness.config import load_config, load_raw
    cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    assert cfg.viewer.profile in ("acrobat", "pdfxchange", "generic")   # "auto" resolved
    names = [r.name for r in cfg.prompts.rules]
    assert names[0] == "untagged-document-notice"          # user rules first
    raw = load_raw(Path(__file__).resolve().parent.parent / "config.example.yaml")
    raw["viewer"]["profile"] = "acrobat"
    names = [r.name for r in build_config(raw).prompts.rules]
    assert "javascript-prompt-requires-operator" in names  # profile rules appended


class _VanishingAdapter(_DlgAdapter):
    """A foreign pop-up that closes by itself after a few checks."""

    def __init__(self, dialogs, vanish_after):
        super().__init__(dialogs)
        self.calls = 0
        self.vanish_after = vanish_after

    def list_dialogs(self, _r):
        self.calls += 1
        if self.calls > self.vanish_after:
            self.dialogs.clear()
        return list(self.dialogs)


def test_transient_obstruction_is_waited_out(monkeypatch):
    ad = _VanishingAdapter([_dlg("NotifyView", "Document opened", ["Open"], owned=False)], vanish_after=3)
    h, calls = _handler(ad, [], [], obstruction_wait_s=30)
    monkeypatch.setattr(h.estop, "sleep", lambda s: None)
    h.handle(Rect(0, 0, 10, 10))
    assert calls == [] and ad.calls == 4
    assert any(r["action"] == "obstruction_wait" for r in h.stats.handled)


def test_persistent_obstruction_still_checkpoints_after_wait(monkeypatch):
    ad = _DlgAdapter([_dlg("NotifyView", "Document opened", ["Open"], owned=False)])
    h, calls = _handler(ad, [], ["dismiss"], obstruction_wait_s=0.05)
    h.handle(Rect(0, 0, 10, 10))
    assert calls == ["obstruction"]


def test_rules_for_other_apps_need_scope(monkeypatch):
    rule = {"name": "notify", "class_re": "#32770", "title_re": "^NotifyView$", "action": "click",
            "button": "Open"}
    ad = _DlgAdapter([_dlg("NotifyView", "Document opened", ["Open"], owned=False)])
    h, calls = _handler(ad, [rule], ["dismiss"])             # default scope: viewer -> not applied
    h.handle(Rect(0, 0, 10, 10))
    assert ad.clicked == [] and calls == ["obstruction"]
    ad = _DlgAdapter([_dlg("NotifyView", "Document opened", ["Open"], owned=False)])
    h, calls = _handler(ad, [{**rule, "scope": "other"}], [])
    h.handle(Rect(0, 0, 10, 10))
    assert ad.clicked == [("NotifyView", "Open")] and calls == []


def test_commented_out_config_sections_load():
    cfg = build_config({"prompts": {"rules": None}, "ocr": None})
    assert cfg.prompts.rules == [] and cfg.ocr.lang == "eng"


def test_crop_ignores_floating_toolbar_on_canvas():
    page = make_page(1)
    vp = _viewport_with_page(page)                       # page at (100, 60)
    from PIL import ImageDraw
    ImageDraw.Draw(vp).rectangle([8, 200, 48, 520], fill=(245, 245, 245))   # tool strip left of the page
    res = crop_to_page(vp, padding=0)
    l, t, r, b = res.box
    assert abs(l - 100) <= 1 and abs(t - 60) <= 1 and abs((r - l) - page.width) <= 2


def test_acrobat_profile_ignores_floating_toolbars():
    cfg = build_config({"viewer": {"profile": "acrobat"}})
    tb = DialogInfo(7, "", "AVL_AVPopup", 1, Rect(0, 0, 50, 300), [], ["Select text", "Add a comment"], True)
    ad = _DlgAdapter([tb])
    h = PromptHandler(cfg.prompts, ad, lambda r, m: (_ for _ in ()).throw(AssertionError(r)),
                      EmergencyStopMonitor(None, None))
    h.handle(None)
    assert h.stats.handled[0]["action"] == "ignore"
    titled = DialogInfo(8, "Something", "AVL_AVPopup", 1, Rect(0, 0, 50, 300), ["?"], ["OK"], True)
    from doc_capture_harness.prompts import rule_matches
    assert not any(rule_matches(r, titled) for r in cfg.prompts.rules if r.name == "acrobat-floating-toolbars")


@pytest.mark.parametrize("grey", [229, 240, 246])
def test_light_grey_canvas_is_still_detected(grey):
    from doc_capture_harness.imaging import layout_issues
    page = make_page(1)
    vp = Image.new("RGB", (800, 900), (grey, grey, grey))
    vp.paste(page, (100, 60))
    res = crop_to_page(vp, padding=0)
    assert not res.fallback and abs(res.box[0] - 100) <= 1 and abs(res.box[1] - 60) <= 1
    assert layout_issues(vp) == []


def test_white_canvas_does_not_block():
    from doc_capture_harness.imaging import layout_issues
    vp = Image.new("RGB", (800, 900), "white")
    vp.paste(make_page(1), (100, 60))
    assert layout_issues(vp) == [] and crop_to_page(vp).fallback


# ----------------------------------------------------------------- full_page_band

def test_full_page_band_finds_page_inside_view():
    from doc_capture_harness.imaging import full_page_band
    vp = Image.new("RGB", (800, 900), CANVAS)
    vp.paste(make_page(1, 600, 780), (100, 60))
    top, bottom = full_page_band(vp)
    assert abs(top - 60) <= 2 and abs(bottom - 840) <= 2


def test_full_page_band_rejects_page_touching_bottom_edge():
    from doc_capture_harness.imaging import full_page_band
    vp = Image.new("RGB", (800, 900), CANVAS)
    vp.paste(make_page(1, 600, 840), (100, 60))     # runs off the bottom of the view
    assert full_page_band(vp) is None


def test_full_page_band_ignores_slice_and_returns_full_page():
    from doc_capture_harness.imaging import full_page_band
    vp = Image.new("RGB", (800, 900), CANVAS)
    vp.paste(make_page(1, 600, 780), (100, 60))     # whole page, fully inside
    vp.paste(make_page(2, 600, 40), (100, 860))     # slice of the next page at the bottom edge
    top, bottom = full_page_band(vp)
    assert abs(top - 60) <= 2 and abs(bottom - 840) <= 2


def test_full_page_band_none_on_plain_white():
    from doc_capture_harness.imaging import full_page_band
    assert full_page_band(Image.new("RGB", (800, 900), "white")) is None


def test_fitted_page_band_accepts_page_filling_view_height():
    # Acrobat fit page: the page fills the view top to bottom; that is a whole page, not a cut-off one
    from doc_capture_harness.imaging import fitted_page_band
    vp = Image.new("RGB", (800, 900), CANVAS)
    vp.paste(make_page(1, 690, 900), (55, 0))
    assert fitted_page_band(vp) == (0, 900)


def test_fitted_page_band_rejects_two_pages_or_slice_only():
    from doc_capture_harness.imaging import fitted_page_band
    vp = Image.new("RGB", (800, 900), CANVAS)
    vp.paste(make_page(1, 600, 840), (100, 60))     # runs off the bottom only
    assert fitted_page_band(vp) is None


def test_acrobat_never_zooms_out_below_fit_page():
    from doc_capture_harness.viewers.profiles import PROFILES
    assert "^-" not in PROFILES["acrobat"]["fit_fallback_keys"]


# ----------------------------------------------------------------- the reported Acrobat dark-theme screen

def _acrobat_dark_view(*, flush=True, panel=True, ai_bar=False, second_page=False):
    """1568x995 view, canvas (29,29,29), as logged on the user's machine."""
    from PIL import ImageDraw
    vw, vh = 1568, 995
    vp = Image.new("RGB", (vw, vh), (29, 29, 29))
    ph = vh if flush else vh - 16
    page = make_page(1, 600, 780).resize((int(ph * 8.5 / 11), ph))
    if second_page:
        page = page.resize((page.width // 2, page.height // 2))
    x = (vw - page.width) // 2
    y = 0 if flush else 8
    vp.paste(page, (x, y))
    if second_page:
        vp.paste(page, (x, y + page.height + 20))
    d = ImageDraw.Draw(vp)
    if panel:   # dark full-height side panel, wider than 15% of the view
        d.rectangle([0, 0, 320, vh - 1], fill=(44, 44, 44))
        d.rectangle([20, 40, 300, 60], fill=(200, 200, 200))     # a little light text in the panel
    d.rectangle([340, 300, 380, 640], fill=(52, 52, 52))          # floating tool strip on the canvas
    if ai_bar:  # bar drawn over the bottom of the page
        d.rectangle([x + 25, vh - 70, x + page.width - 25, vh - 10], fill=(40, 40, 40))
    return vp, (x, y, x + page.width, y + page.height)


@pytest.mark.parametrize("flush", [True, False])
def test_dark_theme_view_from_user_report(flush):
    from doc_capture_harness.imaging import layout_diagnostics, layout_issues
    vp, (x0, y0, x1, y1) = _acrobat_dark_view(flush=flush)
    assert layout_issues(vp) == []                                  # was: page_extends_beyond_view
    d = layout_diagnostics(vp)
    assert d["mode"] == "bright" and d["canvas_rgb"] == [29, 29, 29]
    res = crop_to_page(vp, padding=0)
    l, t, r, b = res.box
    assert not res.fallback
    assert abs(l - x0) <= 2 and abs(r - x1) <= 2                    # side panel and tool strip excluded
    assert abs(t - y0) <= 2 and abs(b - y1) <= 2


def test_dark_theme_continuous_layout_still_detected():
    from doc_capture_harness.imaging import layout_issues
    from doc_capture_harness.models import Flag
    vp, _ = _acrobat_dark_view(flush=False, second_page=True)
    assert layout_issues(vp) == [Flag.MULTI_PAGE_VIEW]


def test_dark_theme_ai_bar_does_not_confuse_crop():
    vp, (x0, y0, x1, y1) = _acrobat_dark_view(ai_bar=True)
    l, t, r, b = crop_to_page(vp, padding=0).box
    assert abs(l - x0) <= 2 and abs(r - x1) <= 2 and abs(t - y0) <= 2 and abs(b - y1) <= 2


@pytest.mark.parametrize("canvas", [(82, 82, 82), (128, 128, 128), (229, 229, 229), (240, 240, 240)])
def test_page_found_on_common_canvas_colours(canvas):
    vp = Image.new("RGB", (900, 900), canvas)
    vp.paste(make_page(1), (150, 60))
    l, t, r, b = crop_to_page(vp, padding=0).box
    assert abs(l - 150) <= 1 and abs(t - 60) <= 1 and abs(r - 750) <= 2 and abs(b - 840) <= 2


def test_acrobat_toolbar_shadow_window_is_ignored():
    """Field run (v1.4.2): the floating toolbar's untitled AVL_AVPopupShadow window was taken
    for an unknown dialog and stopped all 9 documents."""
    cfg = build_config({"viewer": {"profile": "acrobat"}})
    shadow = DialogInfo(9, "", "AVL_AVPopupShadow", 1, Rect(0, 0, 50, 300), [], [], True)
    ad = _DlgAdapter([shadow])
    h = PromptHandler(cfg.prompts, ad, lambda r, m: (_ for _ in ()).throw(AssertionError(r)),
                      EmergencyStopMonitor(None, None))
    h.handle(None)
    assert h.stats.handled[0]["action"] == "ignore"


def test_background_key_events_and_config():
    from doc_capture_harness.config import build_config
    from doc_capture_harness.inputs import key_events

    assert key_events("{RIGHT}") == [(True, 0x27), (False, 0x27)]
    assert key_events("^{PGDN}") == [(True, 0x11), (True, 0x22), (False, 0x22), (False, 0x11)]
    assert key_events("{DOWN 2}") == [(True, 0x28), (False, 0x28)] * 2
    cfg = build_config({"capture": {"background": True}})
    assert cfg.capture.method == "printwindow" and cfg.viewer.background
    assert not build_config({}).viewer.background
