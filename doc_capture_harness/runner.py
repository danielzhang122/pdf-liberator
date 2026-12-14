"""Orchestration: open -> wait for load -> capture pages -> OCR -> report.

The runner is reader-agnostic: it talks to a :class:`ViewerAdapter` and a
:class:`CaptureSource`. On Windows the CLI wires in the pywinauto adapters and
``mss``; the test-suite wires in a simulated viewer.
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import os
import shutil
import stat
import time
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PIL import Image

from . import __version__
from .config import HarnessConfig
from .errors import (CaptureBlocked, EmergencyStop, FocusLost, HarnessError, ResumeMismatch,
                     UserAbort)
from .estop import EmergencyStopMonitor
from .imaging import (changed_fraction, crop_to_page, dhash, fitted_page_band, full_page_band, hamming, is_all_black, isolated_page_box,
                      is_uniform, layout_diagnostics, layout_issues, page_bands, sha256_image,
                      stitch_vertical)
from .logging_utils import event, setup_logging
from .manual import ManualCheckpoint
from .models import EndReason, Flag, NavStatus, PageIndicator, Rect
from .navigation import Navigator, ViewState
from .ocr_pipeline import OcrPipeline
from .prompts import PromptHandler
from .stability import StabilityResult, confirm_stable, wait_for_stable
from .state import Manifest, RunPaths, atomic_write_json, now_iso, sha256_file
from .urls import is_pdf_link, is_url, print_to_pdf, url_stem
from .viewers.base import CaptureSource, ViewerAdapter

AdapterFactory = Callable[[Callable[[str, str], str], EmergencyStopMonitor], ViewerAdapter]
SourceFactory = Callable[[ViewerAdapter], CaptureSource]

EXIT_OK, EXIT_WARNINGS, EXIT_STOPPED, EXIT_FAILED = 0, 2, 3, 4


@dataclass
class PageCapture:
    image: Optional[Image.Image]
    raw_frame: Optional[Image.Image]
    indicator: PageIndicator
    flags: list[str]
    attempts: int
    retry_reasons: list[str]
    info: dict


class Harness:
    def __init__(self, cfg: HarnessConfig, run_dir: Path, adapter_factory: AdapterFactory,
                 source_factory: SourceFactory, *, resume: bool = False, force: bool = False,
                 responder: Optional[Callable[[str, str], str]] = None, skip_ocr: bool = False,
                 skip_pdf: bool = False, extra_stop_files: tuple = (), pause_files: tuple = ()):
        self.cfg = cfg
        self.paths = RunPaths(Path(run_dir))
        self.paths.ensure()
        self.log = setup_logging(self.paths.logs, cfg.logging.level, cfg.logging.console)
        self.adapter_factory = adapter_factory
        self.source_factory = source_factory
        self.resume = resume
        self.force = force
        self.skip_ocr = skip_ocr
        self.skip_pdf = skip_pdf
        self.estop = EmergencyStopMonitor(cfg.safety.estop_hotkey, self.paths.root / cfg.safety.stop_file_name,
                                          extra_stop_files=tuple(extra_stop_files))
        # Pause files: the run's own PAUSE file first, then any extra ones given by the caller.
        self.pause_files = (self.paths.root / "PAUSE",) + tuple(pause_files)
        self.manifest: Optional[Manifest] = None
        self.checkpoint = ManualCheckpoint(cfg.manual, self.estop, diagnostics=self.save_diagnostics,
                                           record=lambda r: self._record_event("manual_checkpoints", r),
                                           responder=responder)
        self.adapter: Optional[ViewerAdapter] = None
        self.source: Optional[CaptureSource] = None
        self.prompts: Optional[PromptHandler] = None
        self.navigator: Optional[Navigator] = None
        self._hashes: dict[int, int] = {}
        self.pipeline: Optional[OcrPipeline] = None
        self._orig_info = None
        self.deadline: Optional[float] = None
        self._first_checkpoint_done = False
        self._timers: dict[str, float] = collections.defaultdict(float)
        self._page_region = None
        self._last_view: Optional[ViewState] = None   # view after the latest observe (navigation)
        self._page_count_hint: Optional[int] = None
        self._placeholder_ocr_ok: Optional[bool] = None

    # ================================================================== helpers
    def _record_event(self, kind: str, payload: dict) -> None:
        if self.manifest is not None:
            self.manifest.add_event(kind, payload)

    def save_diagnostics(self, reason: str) -> dict:
        """Screenshot(s) + JSON state; never raises."""
        ts = time.strftime("%Y%m%d-%H%M%S")
        base = self.paths.diagnostics / f"{ts}_{reason}"
        out: dict = {"prefix": str(base.name)}
        info: dict = {"reason": reason, "ts": now_iso()}
        try:
            if self.adapter is not None and self.source is not None and self.adapter.is_alive():
                wr = self.adapter.window_rect()
                info["window_rect"] = wr.to_dict()
                try:
                    dr = self.adapter.document_rect()
                    info["document_rect"] = dr.to_dict()
                except Exception as exc:
                    info["document_rect_error"] = str(exc)
                rect = wr
                if self.cfg.output.diagnostics_full_screen:
                    try:
                        from . import platform_win as pw
                        rect = pw.virtual_screen()
                    except Exception:
                        pass
                img = self.source.grab(rect)
                img.save(f"{base}_screen.png")
                out["screenshot"] = f"{base.name}_screen.png"
                try:
                    info["dialogs"] = [d.to_dict() for d in self.adapter.list_dialogs(None)]
                except Exception as exc:
                    info["dialogs_error"] = str(exc)
                try:
                    ind = self._indicator()
                    info["indicator"] = {"current": ind.current, "total": ind.total, "raw": ind.raw}
                except Exception as exc:
                    info["indicator_error"] = str(exc)
                try:
                    info["focus"] = self.adapter.focus_info()
                except Exception as exc:
                    info["focus_error"] = str(exc)
        except Exception as exc:
            info["capture_error"] = str(exc)
        try:
            atomic_write_json(Path(f"{base}.json"), info)
            out["json"] = f"{base.name}.json"
        except Exception:
            pass
        return out

    def _sleep(self, s: float) -> None:
        self.estop.sleep(s)

    # ================================================================== document
    def _prepare_document(self):
        raw = self.cfg.document.path
        print_failure = None
        if is_url(raw):
            # A web document has no local file: hash the URL string for resume checks, no copy.
            url = raw
            digest = hashlib.sha256(url.encode()).hexdigest()
            doc = {"path": url, "url": url, "name": url_stem(url), "size": None, "mtime": None,
                   "sha256": digest, "open_copy": False}
            if self.cfg.document.live or is_pdf_link(url):
                src = url
            else:
                # Not a PDF link: print the web page to a PDF with a browser, then treat that PDF as the document.
                exe = self.cfg.viewer.executable or next(
                    (p for p in map(os.path.expandvars, self.cfg.viewer.executable_candidates)
                     if os.path.isfile(p)), None)
                if not exe:
                    raise FileNotFoundError("no browser found to print the web page; set viewer.executable")
                self.paths.work.mkdir(parents=True, exist_ok=True)
                try:
                    src = print_to_pdf(exe, url, self.paths.work / f"{url_stem(url)}.pdf")
                    event(self.log, "web_print", f"printed the web page to {src}")
                except RuntimeError as exc:
                    # Same as rerunning with --live; the failure still goes to the log and the report's errors.
                    event(self.log, "web_print_fallback", f"{exc} Falling back to --live.", level=30)
                    self.cfg.document.live = True
                    src = url
                    print_failure = str(exc)
        else:
            src = Path(raw).expanduser().resolve()
            if not src.is_file():
                raise HarnessError(f"document not found: {src}")
            st = src.stat()
            digest = sha256_file(src)
            doc = {"path": str(src), "name": src.name, "size": st.st_size, "mtime": st.st_mtime,
                   "sha256": digest, "open_copy": self.cfg.document.open_copy}
        if self.resume and self.paths.manifest.exists():
            loaded = Manifest.load(self.paths)
            old = loaded.data["document"]
            if old["sha256"] != digest and not self.force:
                # Leave the existing run untouched.
                raise ResumeMismatch(f"document hash changed since the run started ({old['sha256'][:12]} -> "
                                     f"{digest[:12]}); use --force to resume anyway")
            self.manifest = loaded
            if self.manifest.data["config_fingerprint"] != self.cfg.fingerprint():
                event(self.log, "resume_config_changed",
                      "viewer/capture settings differ from the original run", level=30)
            self.manifest.data["status"] = "running"
            self.manifest.data["end"] = None
        else:
            if self.paths.manifest.exists() and not self.force:
                raise HarnessError(f"{self.paths.manifest} exists; use `resume` or choose another run directory")
            self.manifest = Manifest.create(self.paths, document=doc, viewer=self.cfg.viewer.profile,
                                            config_fingerprint=self.cfg.fingerprint(),
                                            run_id=self.paths.root.name or uuid.uuid4().hex[:8])
            atomic_write_json(self.paths.root / "config.resolved.json", self.cfg.to_dict())
        self.manifest.data["sessions"].append({"started": now_iso(), "resume": self.resume,
                                               "harness_version": __version__})
        if print_failure:
            self._record_event("errors", {"type": "web_print_failed", "fallback": "live", "detail": print_failure})
        self.manifest.save()
        if is_url(raw) or not self.cfg.document.open_copy:
            return src
        # Open a read-only copy so the reader can never write to the original.
        self.paths.work.mkdir(parents=True, exist_ok=True)
        copy = self.paths.work / src.name
        if not copy.exists() or sha256_file(copy) != digest:
            if copy.exists():
                os.chmod(copy, stat.S_IWRITE | stat.S_IREAD)
                copy.unlink()
            shutil.copy2(src, copy)
        os.chmod(copy, stat.S_IREAD)
        return copy

    def _verify_original(self) -> dict:
        if "url" in self.manifest.data["document"]:
            return {"checked": False, "reason": "web document"}
        src = Path(self.manifest.data["document"]["path"])
        try:
            now = sha256_file(src)
        except OSError as exc:
            return {"checked": False, "error": str(exc)}
        ok = now == self.manifest.data["document"]["sha256"]
        if not ok:
            event(self.log, "original_modified", "ORIGINAL DOCUMENT HASH CHANGED DURING RUN", level=40)
        return {"checked": True, "unchanged": ok, "sha256_after": now}

    # ================================================================== observe
    def _doc_rect(self) -> Rect:
        r = self.adapter.document_rect()
        if r.width < 50 or r.height < 50:
            raise HarnessError(f"document viewport too small: {r}")
        return r

    def _check_rect_on_screen(self, r: Rect) -> None:
        layout = self.adapter.screen_layout(r)
        if layout is None:
            return
        vs, mons = layout
        if r.intersect(vs) != r:
            self.checkpoint("offscreen", f"The document area {r.to_dict()} is partly outside the desktop "
                                         f"{vs.to_dict()}. Move/maximize the reader window, then Retry.")
        scales = {m.scale for m in mons}
        if len(mons) > 1:
            event(self.log, "multi_monitor_span", "document area spans several monitors", level=30,
                  monitors=[m.device for m in mons], scales=sorted(s for s in scales if s))
            if len(scales) > 1:
                self.checkpoint("mixed_dpi", "The reader window spans monitors with different scaling. "
                                             "Move it fully onto one monitor, then Retry.")

    @contextlib.contextmanager
    def _timed(self, name: str):
        t0 = time.monotonic()
        try:
            yield
        finally:
            self._timers[name] += time.monotonic() - t0

    def _set_page_region(self, box, view_size) -> None:
        """Remember where the page sits in the view, so stability is judged on the page only."""
        if box:
            l, t, r, b = box
            self._page_region = ((l - 12, t - 12, r + 12, b + 12), tuple(view_size))

    def _stable(self, rect: Optional[Rect] = None, timeout: Optional[float] = None,
                expect: Optional[Image.Image] = None):
        """Wait for the view to stop changing. ``expect`` is a frame already seen stable
        (the view after the last key press): if one fresh frame still matches it, no full
        wait is needed."""
        rect = rect or self._doc_rect()
        self.adapter.park_cursor()
        region = None
        if self._page_region and self._page_region[1] == (rect.width, rect.height):
            region = self._page_region[0]
        with self._timed("render_wait"):
            if expect is not None:
                t0 = time.monotonic()
                img = confirm_stable(expect, lambda: self.source.grab(rect), self.cfg.capture.stability,
                                     sleep=self._sleep, is_busy=self.adapter.is_busy, region=region)
                if img is not None:
                    return StabilityResult(True, img, 2, time.monotonic() - t0, False, 0.0)
            return wait_for_stable(lambda: self.source.grab(rect), self.cfg.capture.stability,
                                   sleep=self._sleep, is_busy=self.adapter.is_busy, timeout_s=timeout,
                                   region=region)

    def _indicator(self) -> PageIndicator:
        with self._timed("page_number"):
            return self.adapter.read_page_indicator()

    def _dialogs(self, rect: Optional[Rect]) -> int:
        with self._timed("dialog_checks"):
            return self.prompts.handle(rect)

    def _wait_if_paused(self) -> bool:
        """Hold the capture while a PAUSE file exists (ours or an extra one). The emergency
        stop still works during the wait. True if the run was paused (the caller must then
        observe the page again, since the operator may have changed it)."""
        if not any(f.exists() for f in self.pause_files):
            return False
        event(self.log, "paused", "paused by PAUSE file; delete it (or press Play) to continue")
        self.manifest.data["paused"] = True
        self.manifest.save()
        t_pause = time.monotonic()
        try:
            while any(f.exists() for f in self.pause_files):
                self.estop.sleep(0.5)
        finally:
            # Time spent paused does not count toward the document time limit, and the flag is
            # cleared even when an emergency stop ends the wait (the stop still propagates).
            if self.deadline is not None:
                self.deadline += time.monotonic() - t_pause
            self.manifest.data["paused"] = False
            self.manifest.save()
        event(self.log, "resumed", "pause cleared; continuing")
        try:
            self.adapter.bring_to_foreground()
        except Exception as exc:  # noqa: BLE001 - best effort
            event(self.log, "focus_restore_failed", str(exc), level=10)
        return True

    def _observe(self) -> ViewState:
        res = self._stable()
        ind = self._indicator()
        self._last_view = ViewState(res.frame, ind, res.stable)
        return self._last_view

    def _settle(self) -> bool:
        """Deal with anything that appeared after a key press (dialogs, other windows over
        the page, the reader losing focus). True if the view may have changed (a dialog or
        a window over the page was dealt with); regaining focus alone does not count."""
        intervened = bool(self._dialogs(self._safe_doc_rect()))
        try:
            if not self.adapter.is_foreground() and not self.adapter.foreground_is_transient():
                event(self.log, "focus_stolen", "another window took the focus; taking it back", level=30,
                      **self.adapter.focus_info())
                self.adapter.bring_to_foreground()
        except Exception as exc:  # noqa: BLE001 - best effort
            event(self.log, "focus_check_failed", str(exc), level=10)
        return intervened

    def _observe_settled(self) -> ViewState:
        """Observe the view after an input. If a pop-up or focus change intervened, it is
        handled first and the view observed again, so a pop-up appearing (or vanishing) is
        never mistaken for a page turn."""
        st = self._observe()
        for _ in range(3):
            if not self._settle():
                return st
            st = self._observe()
        return st

    def _placeholder(self, img: Image.Image) -> Optional[str]:
        pats = self.cfg.capture.placeholder_text_re
        if not pats:
            return None
        if self._placeholder_ocr_ok is None:
            try:
                from .ocr import resolve_tesseract
                resolve_tesseract(self.cfg.ocr)
                self._placeholder_ocr_ok = True
            except Exception as exc:
                event(self.log, "placeholder_check_disabled", f"tesseract unavailable: {exc}", level=30)
                self._placeholder_ocr_ok = False
        if not self._placeholder_ocr_ok:
            return None
        import re
        from .ocr import quick_text
        text = quick_text(img, self.cfg.ocr)
        for p in pats:
            if re.search(p, text):
                return p
        return None

    # ================================================================== startup
    def _open_viewer(self, doc: Path) -> None:
        self.adapter = self.adapter_factory(self.checkpoint, self.estop)
        self.prompts = PromptHandler(self.cfg.prompts, self.adapter, self.checkpoint, self.estop,
                                     record=lambda r: self._record_event("prompts_handled", r))
        if not self.cfg.viewer.attach_only:
            self.adapter.launch(doc)
        self.adapter.attach(doc, self.cfg.viewer.launch_timeout_s)
        self.source = self.source_factory(self.adapter)
        if self.adapter.capture_protected():
            raise CaptureBlocked(
                "The reader window requests exclusion from screen capture (display affinity). "
                "The harness does not bypass this; use a document/reader configuration that permits capture.")
        self.navigator = Navigator(self.cfg, self.adapter, self._observe_settled, self.checkpoint)

    def _wait_until_loaded(self) -> None:
        t0 = time.monotonic()
        deadline = t0 + self.cfg.prompts.startup_timeout_s
        while True:
            self.estop.check()
            try:
                self.adapter.bring_to_foreground()
            except FocusLost:
                pass
            self.prompts.handle(self._safe_doc_rect())
            remaining = max(1.0, deadline - time.monotonic())
            res = self._stable(timeout=min(remaining, self.cfg.capture.stability.timeout_s))
            if self.prompts.handle(self._safe_doc_rect()):
                continue
            ok = res.stable and res.frame is not None and not is_all_black(res.frame)
            ph = self._placeholder(res.frame) if ok else None
            if ok and not ph:
                event(self.log, "document_loaded", f"view stable after {time.monotonic() - t0:.1f}s",
                      frames=res.frames, busy_seen=res.busy_seen)
                return
            if time.monotonic() >= deadline:
                why = (f"placeholder text matched {ph!r}" if ph else
                       "capture is black" if res.frame is not None and is_all_black(res.frame) else
                       "the view never became stable")
                ans = self.checkpoint("startup", f"The document did not finish loading ({why}). "
                                                 "Bring it to a fully rendered state, then choose Retry.")
                deadline = time.monotonic() + self.cfg.prompts.startup_timeout_s
                if ans == "continue":
                    return
            else:
                self._sleep(self.cfg.capture.placeholder_wait_s if ph else 0.5)

    def _with_focus(self, fn):
        """Run ``fn``; if the reader lost focus, ask the operator and retry once."""
        try:
            return fn()
        except FocusLost as exc:
            self.checkpoint("focus_lost", f"{exc}. Click the reader window (without changing the page), "
                                          "then choose Retry.")
            return fn()

    def _isolated(self) -> bool:
        return self.cfg.document.live and bool(self.cfg.viewer.isolate_selectors)

    def _settle_isolated(self, img: Image.Image, box):
        """Apryse paints tiles progressively and unpainted tiles are canvas grey: re-grab until the page box is
        the same twice in a row and (from page 2 on) as tall as page 1 (within 3px), for up to about 6 s."""
        h0 = getattr(self, "_iso_h", None)
        end = time.monotonic() + 6
        while True:
            new = self._stable().frame
            nb = isolated_page_box(new)
            steady = nb is not None and nb == box
            if nb is not None:
                img, box = new, nb
            if steady and (h0 is None or abs(box[3] - box[1] - h0) <= 3):
                break
            if time.monotonic() > end:
                event(self.log, "page_cut_off", "isolated page box did not settle", level=30)
                break
        if h0 is None:
            self._iso_h = box[3] - box[1]
        return img, box

    def _align_page(self, rect: Optional[Rect], img: Image.Image) -> Image.Image:
        """Nudge the view (scroll, or zoom out if the page is bigger than the view) until one whole page is visible."""
        box = isolated_page_box(img) if self._isolated() else None
        if box:  # everything but the page is #808080; Apryse eats scroll/zoom keys
            if box[1] <= 0 or box[3] >= img.height:
                event(self.log, "page_cut_off", "isolated page touches the view edge", level=30)
            return img
        tol = self.cfg.capture.crop.canvas_tolerance
        for _ in range(self.cfg.viewer.align_steps):
            if fitted_page_band(img, tol) is not None:
                return img
            bands = page_bands(img, tol)
            if not bands:
                return img  # no page found, leave it
            a, b = max(bands, key=lambda band: band[1] - band[0])
            if a <= 1 and b >= img.height - 1:
                action = lambda: [self.adapter.send_keys(k) for k in self.cfg.viewer.fit_fallback_keys]
            elif a <= 1:
                action = lambda: self.adapter.scroll_up(1)
            else:
                action = lambda: self.adapter.scroll_down(1)
            self._with_focus(action)
            img = self._stable(rect).frame
        if fitted_page_band(img, tol) is None:
            event(self.log, "page_cut_off", "no whole page in view after nudging", level=30)
        return img

    def _check_layout(self) -> None:
        """Before page 1: nothing drawn over the page, and exactly one page in view (fit_page mode)."""
        if not (self.cfg.capture.layout_check and self.cfg.capture.mode == "fit_page"):
            return
        if self._isolated() and isolated_page_box(self._stable().frame) is not None:
            return
        tol = self.cfg.capture.crop.canvas_tolerance
        reapplied = overlays_accepted = False
        fallback = 0
        single = self.cfg.viewer.single_page_crop
        def zoom_out():
            for k in self.cfg.viewer.fit_fallback_keys:
                self.adapter.send_keys(k)
            self.adapter.first_page()
        while True:
            if not overlays_accepted:
                overlays = self.adapter.find_overlays(self._safe_doc_rect())
                if overlays:
                    event(self.log, "overlay_on_page", ", ".join(overlays), level=30)
                    ans = self.checkpoint(
                        "overlay", f"The reader shows {', '.join(repr(o) for o in overlays)} on top of the page, "
                        "which would hide part of every captured page. Turn it off in the reader (Acrobat AI "
                        "Assistant: Menu > Preferences > Generative AI > untick 'Enable generative AI features', "
                        "then restart Acrobat), then choose Retry.")
                    if ans == "continue":
                        overlays_accepted = True
                    continue
            res = self._stable()
            diag = layout_diagnostics(res.frame, tol)
            self._set_page_region(diag["page_box"], res.frame.size)
            event(self.log, "layout", f"page detected at {diag['page_box']} in a {diag['viewport']} view "
                  f"(canvas {diag['canvas_rgb']}, {diag['mode']})", level=20)
            if diag["page_box"] is None:
                event(self.log, "layout_unknown", "could not locate the page in the view; pages will be "
                      "kept uncropped and flagged for review", level=30)
            issues = layout_issues(res.frame, tol)
            if single and diag["page_box"] is not None:
                if fitted_page_band(res.frame, tol) is not None:
                    return
                issues = issues or ["page cut off in view"]
            elif not issues:
                return
            event(self.log, "layout_problem", ", ".join(issues), level=30, **diag)
            if not reapplied and self.cfg.viewer.prepare_keys:
                # The fit-page key may not have reached the page view; press it again once.
                reapplied = True
                event(self.log, "layout_retry", "re-applying the fit-page zoom and checking again")
                self._with_focus(self.adapter.prepare_view)
                continue
            if single:
                if fallback < self.cfg.viewer.fit_fallback_steps:
                    fallback += 1
                    event(self.log, "layout_zoom_out", f"zooming out one step (step {fallback}) to fit the whole page")
                    self._with_focus(zoom_out)
                    continue
                event(self.log, "warning", "no whole page fits; pages may be cut off", level=30)
                return
            ans = self.checkpoint("layout", "More than one page is visible in the reader (continuous or two-page "
                                  "layout). Set Single Page view (Acrobat: Menu > Preferences > Page Display > "
                                  "Page Layout = Single Page), then choose Retry. Ignore continues anyway (pages "
                                  "will be flagged).")
            if ans == "continue":
                return

    def _safe_doc_rect(self) -> Optional[Rect]:
        try:
            return self.adapter.document_rect()
        except Exception:
            return None

    # ================================================================== capture
    def _capture_page(self, page_no: int, observed: Optional[ViewState] = None) -> PageCapture:
        """Capture the page. ``observed`` is the view the navigation step already waited on
        and checked for dialogs; it is only trusted for the first attempt."""
        c = self.cfg.capture
        retry_reasons: list[str] = []
        last_img, last_raw, flags, info = None, None, [], {}
        ind = PageIndicator()
        attempts = 0
        for attempt in range(1, c.retries + 2):
            attempts = attempt
            self.estop.check()
            flags = []
            expect = observed if attempt == 1 and observed is not None and observed.stable else None
            if expect is None and self._dialogs(self._safe_doc_rect()):
                self._sleep(0.3)
            rect = self._doc_rect()
            self._check_rect_on_screen(rect)
            t0 = time.monotonic()
            res = self._stable(rect, expect=expect.frame if expect is not None else None)
            info = {"stability_s": round(res.elapsed_s, 3), "frames": res.frames,
                    "busy_seen": res.busy_seen, "document_rect": rect.to_dict()}
            if self._dialogs(rect):              # a dialog popped up during capture
                retry_reasons.append("dialog_during_capture")
                continue
            img = res.frame
            last_raw = img
            ind = expect.indicator if expect is not None else self._indicator()
            if self.prompts.ignored_handles:
                # An ignored dialog/window still open over the page: keep the capture, flag it.
                covering = [d.title or d.class_name for d in self.adapter.list_dialogs(rect)
                            if d.handle in self.prompts.ignored_handles and d.rect.intersects(rect)]
                if covering:
                    flags.append(Flag.OBSTRUCTED)
                    info["covered_by"] = covering
            if not res.stable:
                flags.append(Flag.UNSTABLE)
                retry_reasons.append(Flag.UNSTABLE)
                last_img = img
                continue
            if is_all_black(img):
                flags.append(Flag.ALL_BLACK)
                retry_reasons.append(Flag.ALL_BLACK)
                last_img = img
                self.save_diagnostics(f"page{page_no:04d}_black")
                self._sleep(1.0)
                continue
            ph = self._placeholder(img)
            if ph:
                flags.append(Flag.PLACEHOLDER)
                retry_reasons.append(f"{Flag.PLACEHOLDER}:{ph}")
                last_img = img
                self._sleep(c.placeholder_wait_s)
                continue
            if c.mode == "fit_page" and self.cfg.viewer.single_page_crop:
                img = self._align_page(rect, img)
                last_raw = img
            if c.mode == "scroll":
                img, sflags, sinfo, last_raw = self._scroll_capture(page_no, rect, img, ind)
                flags += sflags
                info.update(sinfo)
            last_img = img
            info["capture_s"] = round(time.monotonic() - t0, 3)
            break
        else:
            if last_img is None:
                flags.append(Flag.CAPTURE_FAILED)
            self.save_diagnostics(f"page{page_no:04d}_retries_exhausted")
        if last_img is not None and is_uniform(last_img, c.blank_std_threshold):
            flags.append(Flag.BLANK)
        return PageCapture(last_img, last_raw, ind, flags, attempts, retry_reasons, info)

    def _scroll_capture(self, page_no: int, rect: Rect, first: Image.Image, ind0: PageIndicator):
        sc = self.cfg.capture.scroll
        slices = [first]
        flags: list[str] = []
        crossed = False
        last_view = first
        for _ in range(sc.max_slices - 1):
            self.adapter.scroll_down(sc.wheel_notches)
            res = self._stable(rect)
            last_view = res.frame
            ind = self._indicator()
            if ind0.readable and ind.readable and ind.current != ind0.current:
                crossed = True
                break
            if changed_fraction(slices[-1], res.frame, self.cfg.capture.stability.pixel_threshold) \
                    <= self.cfg.capture.same_page_threshold:
                break   # bottom of page reached
            slices.append(res.frame)
        else:
            flags.append(Flag.SLICES_TRUNCATED)
        if self.cfg.output.save_raw_slices:
            d = self.paths.slices / f"page_{page_no:04d}"
            d.mkdir(parents=True, exist_ok=True)
            for i, s in enumerate(slices):
                s.save(d / f"slice_{i:03d}.png")
        stitched, matches = stitch_vertical(slices, sc.template_rows, sc.max_mean_diff, sc.min_template_std)
        if any((not m.accepted) or m.ambiguous for m in matches):
            flags.append(Flag.STITCH_UNCERTAIN)
        if crossed:
            flags.append(Flag.BOUNDARY_CROSSED)
            # Return to the top of this page's successor is handled by advance();
            # step back so the viewer is on this page again.
            self.adapter.prev_page()
            last_view = self._stable(rect).frame
        # `last_view` is what the viewer shows now; navigation compares against it.
        return stitched, flags, {"slices": len(slices),
                                 "stitch": [{"offset": m.offset, "diff": round(m.mean_diff, 2),
                                             "ambiguous": m.ambiguous, "accepted": m.accepted} for m in matches]}, last_view

    def _save_page(self, page_no: int, cap: PageCapture, nav_flags: list[str], timings: dict) -> dict:
        flags = list(dict.fromkeys(nav_flags + cap.flags))
        rec = {"page": page_no, "attempts": cap.attempts, "retries": cap.attempts - 1,
               "retry_reasons": cap.retry_reasons, "indicator": {"current": cap.indicator.current,
               "total": cap.indicator.total, "raw": cap.indicator.raw, "source": cap.indicator.source},
               "timings": timings, **cap.info, "captured_at": now_iso()}
        if cap.image is None:
            rec.update(status="failed", flags=flags)
            self.manifest.set_page(page_no, rec)
            return rec
        img = cap.image
        tol = self.cfg.capture.crop.canvas_tolerance
        band = None
        iso_box = isolated_page_box(img) if self._isolated() else None
        if iso_box:
            img, iso_box = self._settle_isolated(img, iso_box)
        if iso_box is None and self.cfg.viewer.single_page_crop and len(page_bands(img, tol) or []) > 1:
            band = full_page_band(img, tol)
        if iso_box:
            img = img.crop(iso_box)
            rec["crop_box"] = list(iso_box)
        elif band is not None:
            # More than one band in view: keep only the whole-page band.
            img = img.crop((0, band[0], img.width, band[1]))
            rec["page_band"] = list(band)
        elif self.cfg.capture.layout_check and self.cfg.capture.mode == "fit_page":
            flags += layout_issues(img, tol)
        if self.cfg.capture.crop.auto_page and iso_box is None:
            cc = self.cfg.capture.crop
            cr = crop_to_page(img, cc.canvas_tolerance, cc.padding, cc.min_page_fraction)
            img = cr.image
            rec["crop_box"] = list(cr.box)
            if not cr.fallback and self.cfg.capture.mode == "fit_page" and band is None:
                self._set_page_region(cr.box, cap.image.size)
            rec["canvas_color"] = cr.canvas_color
            if cr.fallback:
                flags.append(Flag.CROP_FALLBACK)
        if cap.indicator.readable and cap.indicator.current != page_no:
            flags.append(Flag.INDICATOR_MISMATCH)
        h = dhash(img)
        dups = [p for p, ph in self._hashes.items()
                if p != page_no and p != page_no - 1 and hamming(ph, h) <= self.cfg.capture.duplicate_hash_distance]
        if dups:
            flags.append(Flag.DUPLICATE)
            rec["duplicate_of"] = dups
        self._hashes[page_no] = h
        path = self.paths.page_png(page_no)
        img.save(path, compress_level=self.cfg.output.png_compress_level)
        rec.update(status="captured", image=str(path.relative_to(self.paths.root)).replace("\\", "/"),
                   size=list(img.size), sha256=sha256_image(img), dhash=f"{h:064x}",
                   flags=list(dict.fromkeys(flags)))
        self.manifest.set_page(page_no, rec)
        event(self.log, "page_captured", f"page {page_no} captured", level=10, page=page_no,
              attempts=cap.attempts, flags=rec["flags"], size=rec["size"])
        return rec

    # ================================================================== main loop
    def _known_total(self, ind: PageIndicator) -> tuple[Optional[int], str]:
        known = self.cfg.document.known_page_count
        if known is not None:
            if ind.total is not None and ind.total != known:
                event(self.log, "page_count_disagreement",
                      f"known_page_count={known} but viewer reports {ind.total}", level=30)
                self.manifest.data["page_count_disagreement"] = {"known": known, "viewer": ind.total}
            return known, "known_page_count"
        if ind.total is not None and self.navigator.indicator_trusted:
            return ind.total, "viewer_indicator"
        if self._page_count_hint:
            return self._page_count_hint, "viewer_page_count"
        return None, "unknown"

    def _end(self, reason: EndReason, detail: str, last_page: int) -> None:
        self.manifest.data["end"] = {"reason": reason.value, "detail": detail, "last_page": last_page,
                                     "ts": now_iso()}
        self.manifest.save()
        event(self.log, "end_of_document", f"{reason.value}: {detail}", last_page=last_page)

    def _capture_loop(self) -> None:
        start = self.manifest.next_page_to_capture(self.cfg.document.start_page)
        for n in self.manifest.captured_pages():          # duplicate detection across sessions
            dh = self.manifest.page(n).get("dhash")
            if dh:
                self._hashes[n] = int(dh, 16)
        max_pages = self.cfg.document.max_pages
        known, known_src = self._known_total(PageIndicator())
        if known is not None and start > known:
            # Every page of the document was captured in an earlier session.
            event(self.log, "resume_position", f"all {known} page(s) were already captured; finishing")
            self._end(EndReason.KNOWN_PAGE_COUNT, f"{known_src}={known} (already captured)", known)
            return
        t_nav = time.monotonic()
        last_rec = self.manifest.page(start - 1) if start > 1 else None
        if last_rec and last_rec.get("status") == "captured":
            # Resume: return to the last captured page (recognised by its saved image when the
            # page number is not readable) and move on from there exactly like a normal run, so
            # a run that stopped at the last page simply finishes.
            last = start - 1
            event(self.log, "resume_position", f"resuming: returning to page {last} (last captured), "
                  "then continuing", page=start)
            ok, state = self._with_focus(lambda: self.navigator.goto(last, verify=lambda st: self._matches_saved(last, st)))
            if not ok:
                self.checkpoint("goto_start", f"Could not verify the reader is on page {last}. "
                                              f"Navigate to page {last} and choose Retry.")
                state = self._observe()
            nav_flags = self._advance_from(last, state)
            if nav_flags is None:
                return
        else:
            if start > 1:
                event(self.log, "resume_position", f"resuming at page {start}", page=start)
            ok, state = self._with_focus(lambda: self.navigator.goto(start))
            if not ok:
                self.checkpoint("goto_start", f"Could not verify the reader is on page {start}. "
                                              f"Navigate to page {start} and choose Retry.")
                state = self._observe()
            nav_flags = []
        page = start
        nav_s = time.monotonic() - t_nav
        t_loop, pages_done = time.monotonic(), 0
        t_prev, timers_prev = time.monotonic(), dict(self._timers)
        observed: Optional[ViewState] = None
        while True:
            self.estop.check()
            if self._wait_if_paused():
                observed = None
            if self.deadline is not None and time.monotonic() > self.deadline:
                raise UserAbort(f"document time limit of {self.cfg.document.time_limit_minutes} min reached "
                                f"before page {page} (resume to continue)")
            total, total_src = self._known_total(state.indicator)
            self.manifest.data["expected_pages"] = {"count": total, "source": total_src}
            if page > max_pages:
                self._end(EndReason.MAX_PAGES, f"max_pages={max_pages}", page - 1)
                return
            t0 = time.monotonic()
            cap = self._capture_page(page, observed)
            cap_s = time.monotonic() - t0
            self._save_page(page, cap, nav_flags, {"navigation_s": round(nav_s, 3), "capture_s": round(cap_s, 3)})
            if self.pipeline is not None:
                self.pipeline.submit(page)
                self.pipeline.poll()
            pages_done += 1
            now = time.monotonic()
            rate = (now - t_loop) / pages_done
            cycle = now - t_prev
            part = {k: self._timers[k] - timers_prev.get(k, 0.0)
                    for k in ("render_wait", "dialog_checks", "page_number")}
            other = max(0.0, cycle - sum(part.values()))
            t_prev, timers_prev = now, dict(self._timers)
            tot = total or None
            eta = f", ETA {((tot - page) * rate) / 60:.1f} min" if tot and tot > page else ""
            event(self.log, "progress", f"page {page}/{tot or '?'} captured in {cycle:.1f}s "
                  f"[render wait {part['render_wait']:.1f}, dialog checks {part['dialog_checks']:.1f}, "
                  f"page number {part['page_number']:.1f}, keys/other {other:.1f}] "
                  f"avg {rate:.1f}s/page{eta}; OCR done {self.pipeline.done if self.pipeline else 0}, "
                  f"queued {len(self.pipeline.pending) if self.pipeline else 0}", page=page,
                  seconds=round(cycle, 2), **{f"{k}_s": round(v, 2) for k, v in part.items()})
            state = ViewState(cap.raw_frame if cap.raw_frame is not None else state.frame,
                              cap.indicator if cap.indicator.readable else state.indicator, True)
            t_nav = time.monotonic()
            nav_flags = self._advance_from(page, state)
            if nav_flags is None:
                return
            observed = self._last_view
            nav_s = time.monotonic() - t_nav
            page += 1

    def _matches_saved(self, n: int, st: ViewState) -> bool:
        """Does the current view show the page saved as page ``n`` (by image hash)?"""
        rec = self.manifest.page(n) or {}
        if not rec.get("dhash") or st.frame is None:
            return False
        cc = self.cfg.capture.crop
        img = crop_to_page(st.frame, cc.canvas_tolerance, cc.padding, cc.min_page_fraction).image \
            if cc.auto_page else st.frame
        dist = hamming(dhash(img), int(rec["dhash"], 16))
        event(self.log, "resume_verify", f"view vs saved page {n}: hash distance {dist}", level=10)
        return dist <= 12

    def _advance_from(self, page: int, state: ViewState) -> Optional[list[str]]:
        """Move from ``page`` to ``page + 1``. Returns the navigation flags for the
        next page, or None when the document has ended (the end is recorded)."""
        max_pages = self.cfg.document.max_pages
        total, total_src = self._known_total(state.indicator)
        if total is not None and page >= total:
            self._end(EndReason.INDICATOR_TOTAL if total_src == "viewer_indicator" else EndReason.KNOWN_PAGE_COUNT,
                      f"{total_src}={total}", page)
            return None
        if page >= max_pages:
            self._end(EndReason.MAX_PAGES, f"max_pages={max_pages}", page)
            return None
        outcome = self.navigator.advance(page, state, total if total_src in ("known_page_count", "viewer_page_count") else None,
                                          goto_total=total)
        nav_flags = list(outcome.flags)
        while outcome.status == NavStatus.FAILED:
            self.save_diagnostics(f"page{page:04d}_nav_failed")
            self._record_event("errors", {"type": "navigation_failed", "page": page, "detail": outcome.reason})
            ans = self.checkpoint("navigation_failed",
                                  f"Could not advance from page {page} to {page + 1}: {outcome.reason}.\n"
                                  f"Navigate the reader to page {page + 1} yourself, then choose Retry to "
                                  "verify it, Ignore to accept the current view as that page, or Abort.")
            if ans == "skip":
                self._end(EndReason.NAVIGATION_FAILED, outcome.reason, page)
                return None
            cur = self._observe()
            ind = self.navigator._ind(cur.indicator)
            if ans == "continue":
                nav_flags = [Flag.MANUAL_OVERRIDE]
                if ind.readable and ind.current != page + 1:
                    self.navigator.indicator_trusted = False
                    event(self.log, "indicator_untrusted", "operator override contradicts indicator", level=30)
                break
            prev_ind = self.navigator._ind(state.indicator)
            if (ind.readable and prev_ind.readable and ind.current == page + 1) or \
                    (not ind.readable and self.navigator._differs(state.frame, cur.frame)):
                nav_flags = [Flag.MANUAL_OVERRIDE]
                break
            outcome = self.navigator.advance(page, state, total if total_src in ("known_page_count", "viewer_page_count") else None,
                                          goto_total=total)
            nav_flags = list(outcome.flags)
        if outcome.status == NavStatus.END:
            self._end(outcome.end_reason or EndReason.STALL_UNCONFIRMED, outcome.reason, page)
            return None
        return nav_flags

    # ================================================================== OCR
    def _orig(self):
        """Page sizes/metadata of the original PDF (read once, never decrypted); None for a web document."""
        if "url" in self.manifest.data["document"]:
            return None
        if self._orig_info is None:
            from .pdf_output import OriginalInfo
            self._orig_info = OriginalInfo(Path(self.manifest.data["document"]["path"]))
        return self._orig_info

    def _ensure_pipeline(self) -> OcrPipeline:
        if self.pipeline is None:
            from .pdf_output import make_width_fn
            width_fn = make_width_fn(self.cfg, self._orig()) if not self.skip_pdf else None
            self.pipeline = OcrPipeline(self.cfg, self.paths, self.manifest, width_fn)
            event(self.log, "ocr_pipeline", f"{self.pipeline.workers} parallel OCR worker(s)")
        return self.pipeline

    def run_ocr(self, redo: bool = False) -> dict:
        from .ocr import resolve_tesseract

        cmd = resolve_tesseract(self.cfg.ocr)
        t0 = time.monotonic()
        m = self.manifest
        pipe = self._ensure_pipeline()
        for n in m.captured_pages():
            rec = m.page(n)
            if n in pipe.pending:
                continue
            if redo or not rec.get("ocr") or not self.paths.page_txt(n).exists():
                pipe.submit(n)
        remaining = len(pipe.pending)
        event(self.log, "ocr_start", f"OCR: {remaining} page(s) still to process "
              f"({pipe.done} done during capture), {pipe.workers} worker(s)", tesseract=cmd,
              lang=self.cfg.ocr.lang, psm=self.cfg.ocr.psm)
        last_report = [time.monotonic()]

        def progress(done, total):
            if time.monotonic() - last_report[0] > 10:
                last_report[0] = time.monotonic()
                event(self.log, "ocr_progress", f"OCR {done}/{total} remaining pages done")

        pipe.drain(self.estop.check, progress)
        self._write_combined()
        total = round(time.monotonic() - t0, 3)
        m.data["timings"]["ocr_after_capture_s"] = total
        m.data["timings"]["ocr_cpu_s"] = round(sum((m.page(n).get("ocr") or {}).get("seconds", 0)
                                                    for n in m.captured_pages()), 3)
        m.data["ocr_engine"] = {"tesseract_cmd": cmd, "lang": self.cfg.ocr.lang, "psm": self.cfg.ocr.psm,
                                "oem": self.cfg.ocr.oem, "workers": pipe.workers}
        if pipe.failed:
            m.data["ocr_engine"]["failed_pages"] = sorted(pipe.failed)
        try:
            import pytesseract
            m.data["ocr_engine"]["tesseract_version"] = str(pytesseract.get_tesseract_version())
        except Exception:
            pass
        m.save()
        return {"seconds": total}

    def _write_combined(self) -> None:
        from .state import atomic_write_text
        m = self.manifest
        nums = m.page_numbers()
        if not nums:
            atomic_write_text(self.paths.ocr / "combined.txt", "")
            return
        parts = []
        for n in range(1, max(nums) + 1):
            rec = m.page(n)
            if rec is None or rec.get("status") != "captured":
                status = "not captured" if rec is None else rec.get("status", "unknown")
                parts.append(f"===== Page {n} (MISSING: {status}) =====\n")
                continue
            txt = self.paths.page_txt(n)
            body = txt.read_text(encoding="utf-8") if txt.exists() else "(no OCR output)\n"
            parts.append(f"===== Page {n} =====\n{body}")
        text = "\n".join(parts)
        atomic_write_text(self.paths.ocr / "combined.txt", text)
        if self.cfg.ocr.combined_copy_path:
            atomic_write_text(Path(self.cfg.ocr.combined_copy_path), text)

    # ================================================================== entry points
    def run(self) -> int:
        from .report import write_report

        t0 = time.monotonic()
        self.estop.start()
        own_pause = self.pause_files[0]
        if own_pause.exists():
            # A stale PAUSE file from an earlier session must not hold a resumed run.
            own_pause.unlink()
        code = EXIT_FAILED
        try:
            doc = self._prepare_document()
            event(self.log, "run_start", f"run dir {self.paths.root}", document=self.cfg.document.path,
                  viewer=self.cfg.viewer.profile, resume=self.resume)
            ocr_on = self.cfg.ocr.enabled and not self.skip_ocr
            if ocr_on:
                from .ocr import resolve_tesseract
                try:
                    resolve_tesseract(self.cfg.ocr)
                except FileNotFoundError as exc:
                    raise HarnessError(f"{exc} Run `python -m doc_capture_harness doctor` for setup help.")
            if self.cfg.document.time_limit_minutes:
                self.deadline = time.monotonic() + self.cfg.document.time_limit_minutes * 60
            if self.manifest.data.get("status_capture") == "complete" and self.resume:
                event(self.log, "capture_already_complete", "capture finished earlier; running OCR/report only")
            else:
                t_open = time.monotonic()
                self._open_viewer(doc)
                self._wait_until_loaded()
                if self.cfg.document.live:
                    # Before prepare_view, whose click takes focus back from the address bar.
                    self._with_focus(self.adapter.hide_overlays)
                if self.cfg.viewer.setup_checkpoint:
                    self.checkpoint("setup", self.cfg.viewer.setup_checkpoint)
                self._with_focus(self.adapter.prepare_view)
                self._wait_until_loaded()
                self._check_layout()
                orig = self._orig()
                if orig is not None and orig.readable:
                    labels = orig.page_labels()
                    if labels and labels != [str(i) for i in range(1, len(labels) + 1)]:
                        self.adapter.page_labels = labels
                        event(self.log, "page_labels", f"document has page labels ({labels[0]} ... "
                              f"{labels[-1]}); the go-to-page dialog is given labels")
                if self.cfg.document.known_page_count is None:
                    self._page_count_hint = self._with_focus(self.adapter.page_count_hint)
                    if self._page_count_hint:
                        event(self.log, "page_count", f"the reader reports {self._page_count_hint} page(s); "
                              "capture stops after the last one")
                        if orig is not None and orig.readable and orig.page_count and \
                                orig.page_count != self._page_count_hint:
                            event(self.log, "page_count_disagreement", f"the PDF file has {orig.page_count} "
                                  f"page(s), the reader shows {self._page_count_hint}; using the reader's count",
                                  level=30)
                env = self.adapter.environment_info()
                env["dpi_awareness_requested"] = os.environ.get("DOC_CAPTURE_DPI_MODE", "")
                self.manifest.data["environment"] = env
                self.manifest.data["timings"]["open_s"] = round(time.monotonic() - t_open, 3)
                self.manifest.save()
                if ocr_on:
                    self._ensure_pipeline()
                t_cap = time.monotonic()
                self._capture_loop()
                self.manifest.data["timings"]["capture_s"] = round(
                    self.manifest.data["timings"].get("capture_s", 0) + time.monotonic() - t_cap, 3)
                self.manifest.data["timings"]["capture_breakdown_s"] = {
                    k: round(v, 2) for k, v in self._timers.items()}
                self.manifest.data["status_capture"] = "complete"
                self.manifest.save()
                if self.cfg.viewer.close_on_finish:
                    self.adapter.close()
                    self.prompts.handle(None)
            if ocr_on:
                self.run_ocr()
            if self.cfg.pdf.enabled and not self.skip_pdf:
                self.make_pdf()
            self.manifest.data["status"] = "completed"
            code = EXIT_OK
        except (EmergencyStop, KeyboardInterrupt) as exc:
            self._fail("stopped", EndReason.EMERGENCY_STOP, str(exc) or "Ctrl+C")
            code = EXIT_STOPPED
        except UserAbort as exc:
            self._fail("aborted", EndReason.USER_ABORT, str(exc))
            code = EXIT_STOPPED
        except Exception as exc:  # noqa: BLE001 - top-level guard
            event(self.log, "run_error", f"{type(exc).__name__}: {exc}", level=40,
                  traceback=traceback.format_exc())
            self._fail("failed", EndReason.ERROR, f"{type(exc).__name__}: {exc}")
            code = EXIT_FAILED
        finally:
            self.estop.stop()
            if self.pipeline is not None:
                self.pipeline.close(cancel=True)
            if self.manifest is not None:
                self.manifest.data["timings"]["last_session_s"] = round(time.monotonic() - t0, 3)
                self.manifest.data["document_integrity"] = self._verify_original()
                self.manifest.data["input_fallback_uses"] = getattr(
                    getattr(self.adapter, "inputs", None), "fallback_uses", 0)
                self.manifest.finalize()
                summary = write_report(self.manifest, self.paths)
                pdf_bad = bool(summary.get("pdf")) and not summary["pdf"]["verification"]["ok"]
                if code == EXIT_OK and (summary["pages_needing_review"] or summary["end_is_uncertain"]
                                        or not summary["document_unchanged"] or pdf_bad):
                    code = EXIT_WARNINGS
                event(self.log, "run_finished", f"exit code {code}", status=self.manifest.data["status"],
                      report=str(self.paths.report_md))
            if self.source is not None:
                self.source.close()
        return code

    def _fail(self, status: str, reason: EndReason, detail: str) -> None:
        if self.manifest is None:
            return
        self.save_diagnostics(status)
        self.manifest.data["status"] = status
        if not self.manifest.data.get("end"):
            last = max(self.manifest.captured_pages(), default=0)
            self.manifest.data["end"] = {"reason": reason.value, "detail": detail, "last_page": last,
                                         "ts": now_iso()}
        self.manifest.add_event("errors", {"type": status, "detail": detail})
        event(self.log, f"run_{status}", detail, level=40)

    def make_pdf(self, **kwargs) -> dict:
        from .pdf_output import build_pdf
        kwargs.setdefault("orig", self._orig())
        return build_pdf(self.cfg, self.manifest, self.paths, estop=self.estop, **kwargs)

    def pdf_only(self, **kwargs) -> int:
        from .report import write_report
        self.manifest = Manifest.load(self.paths)
        res = self.make_pdf(**kwargs)
        self.manifest.finalize()
        summary = write_report(self.manifest, self.paths)
        ok = res["verification"]["ok"] and not summary["pages_needing_review"]
        return EXIT_OK if ok else EXIT_WARNINGS

    def ocr_only(self, redo: bool) -> int:
        from .report import write_report
        self.manifest = Manifest.load(self.paths)
        try:
            self.run_ocr(redo=redo)
        finally:
            if self.pipeline is not None:
                self.pipeline.close(cancel=True)
        self.manifest.finalize()
        summary = write_report(self.manifest, self.paths)
        return EXIT_WARNINGS if summary["pages_needing_review"] else EXIT_OK
