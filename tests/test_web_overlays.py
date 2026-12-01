from PIL import Image, ImageDraw

from doc_capture_harness.cli import _apply_overrides, build_parser
from doc_capture_harness.imaging import isolated_page_box
from doc_capture_harness.web_overlays import hide_script


def test_isolated_page_box_is_exact_page():
    img = Image.new("RGB", (400, 300), (128, 128, 128))
    d = ImageDraw.Draw(img)
    d.rectangle([100, 20, 299, 279], fill=(255, 255, 255))
    d.rectangle([100, 100, 299, 130], fill=(128, 128, 128))  # grey stripe inside the page
    assert isolated_page_box(img) == (100, 20, 300, 280)
    d.rectangle([100, 20, 299, 279], fill=(10, 20, 90))  # dark-blue cover
    assert isolated_page_box(img) == (100, 20, 300, 280)


def test_isolated_page_box_ignores_window_frame_and_shadow():
    img = Image.new("RGB", (400, 300), (128, 128, 128))
    d = ImageDraw.Draw(img)
    d.rectangle([97, 17, 302, 282], fill=(118, 118, 118))  # drop-shadow ring
    d.rectangle([100, 20, 299, 279], fill=(255, 255, 255))
    d.rectangle([0, 0, 399, 299], outline=(51, 51, 51), width=2)  # dark window frame
    assert isolated_page_box(img) == (100, 20, 300, 280)


def test_isolated_page_box_none_without_painted_canvas():
    img = Image.new("RGB", (100, 100), (255, 255, 255))
    ImageDraw.Draw(img).rectangle([40, 40, 60, 60], fill=(0, 0, 0))
    assert isolated_page_box(img) is None


def test_isolated_page_box_none_when_all_grey():
    assert isolated_page_box(Image.new("RGB", (50, 50), (128, 128, 128))) is None


def test_hide_script_contains_selectors_and_timer():
    s = hide_script(["a", "b"])
    assert s.startswith("javascript:void(")
    assert '"a,b"' in s
    assert "setInterval" in s


def test_hide_script_isolate_only_when_given():
    assert "plIso" not in hide_script(["a"])
    s = hide_script(["a"], [".pageContainer"])
    assert "plIso" in s and '".pageContainer"' in s and "\n" not in s


def test_hide_script_fits_apryse_viewer():
    assert "FitPage" in hide_script(["a"])


def test_hide_script_pages_with_own_key_listener():
    s = hide_script(["a"])
    assert "getFitMode" in s and "setCurrentPage" in s and "keydown" in s


def test_cli_live_flag_sets_document_live():
    args = build_parser().parse_args(["run", "https://example.com/doc", "--live"])
    raw = _apply_overrides({}, args)
    assert raw["document"]["live"] is True


def test_cli_without_live_flag_leaves_document_live_unset():
    args = build_parser().parse_args(["run", "https://example.com/doc.pdf"])
    raw = _apply_overrides({}, args)
    assert "live" not in raw.get("document", {})
