"""Cross-platform OCR for pre-Confirm item identity checks.

Deployment target is a Linux VM, so the primary backends need no Windows:

1. **Glyph matcher** (:class:`GlyphTemplateOcr`) -- pure Python/numpy/Pillow,
   zero external binaries. Exact OSRS bitmap-font glyphs harvested offline
   from saved RuneLite frames (labelled with WinRT OCR on a Windows dev box,
   then alignment-verified) live in ``templates/ocr_font/templates.json``.
   A text is only returned when *every* segmented glyph matches a template
   with high confidence and a margin over the runner-up character; otherwise
   it falls through (never hallucinates).
2. **Tesseract CLI** (:class:`TesseractOcr`) -- ``shutil.which("tesseract")``,
   PNG bytes on stdin, ``--psm 7``. The Linux-standard OCR.
3. **WinRT** (:class:`WinRtOcr`) -- optional fallback, Windows only
   (``os.name == "nt"`` + PowerShell), via ``ocr_winrt.ps1``.

:meth:`CompositeOcr.read_many` / :func:`default_ocr` implement that order.
The high-level helpers use the glyph matcher directly on the original
frame (1x masks) when ``ocr is None``, falling back to the composite for
anything unconfident; an injected ``ocr`` object (mock, WinRtOcr, ...)
always receives the preprocessed batch exactly as before.

Fail-closed contract: callers must treat any exception/empty/mismatch as
"identity not proven -- do not Confirm". :func:`setup_name_matches` and
:func:`find_label_matches` never raise for OCR/frame problems;
:func:`read_setup_item_name_candidates` and :func:`read_search_label_map`
propagate :class:`OcrError` (and ``ValueError`` for invalid geometry).

Preprocessing recipes are the calibrated ones verified on saved RuneLite
frames: setup ROI (340,150,910,200), luminance > 115, 3x Lanczos, 40px
border (both polarities); search labels are colour crops upscaled 3x.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import re
import subprocess
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

__all__ = [
    "OcrError",
    "OcrUnavailableError",
    "WinRtOcr",
    "TesseractOcr",
    "GlyphTemplateOcr",
    "CompositeOcr",
    "DefaultOcr",
    "default_ocr",
    "ocr_backend_status",
    "any_ocr_available",
    "clear_ocr_cache",
    "SETUP_NAME_ROI",
    "preprocess_setup_name_primary",
    "preprocess_setup_name_secondary",
    "search_label_region",
    "preprocess_search_label",
    "normalize_item_name",
    "names_match",
    "read_setup_item_name_candidates",
    "setup_name_matches",
    "read_search_label_map",
    "find_label_matches",
]

SETUP_NAME_ROI = (340, 150, 910, 200)

_SEARCH_ICON_CX = (68, 348, 628)
_SEARCH_Y = ((694, 743), (755, 804))  # row 0, row 1

_TEMPLATES_PATH = Path(__file__).parent / "templates" / "ocr_font" / "templates.json"

# Backend-availability cache (shutil.which results + glyph templates).
# Tests that mock shutil.which should call clear_ocr_cache() first.
_WHICH_CACHE: dict[str, str | None] = {}
_TEMPLATES_CACHE: dict | None = None
_TEMPLATES_ERROR: str | None = None

# Per-frame OCR text-extraction dedup (bounded FIFO). The GE setup gate
# calls setup_name_matches(confusable=False) then, on failure,
# (confusable=True) on the SAME frame: extraction (glyph + external
# WinRT/tesseract) must run at most once per unique frame image, while
# the exact/confusable *matching* predicates stay caller-applied and
# unchanged. Entries hold [initial_candidates, seen_or_None] where
# seen is the external-fallback list computed lazily only after an
# exact miss (exactly as the uncached flow). Exceptions are never
# cached. Keys include the ROI pixel hash + shape + injected-ocr id.
_OCR_DEDUP_LOCK = threading.RLock()
_SETUP_CAND_CACHE: "OrderedDict[tuple, list]" = OrderedDict()
_LABEL_MAP_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_LABEL_BAND_CACHE: "OrderedDict[tuple, str]" = OrderedDict()
_OCR_CACHE_MAX = 32


def _cache_put(cache, key, value, maxlen=None) -> None:
    cache[key] = value
    cache.move_to_end(key)
    limit = _OCR_CACHE_MAX if maxlen is None else int(maxlen)
    while len(cache) > limit:
        cache.popitem(last=False)


def _roi_key(frame, roi, ocr):
    # Dedup only the default (ocr=None) production path. Injected ocr
    # objects are never cached: id()-based keys can be recycled after
    # a fake is freed, which would poison later calls on same pixels.
    if ocr is not None:
        return None
    x1, y1, x2, y2 = roi
    crop = np.asarray(frame)[y1:y2, x1:x2]
    digest = hashlib.sha1(crop.tobytes()).hexdigest()
    return (digest, tuple(crop.shape), str(crop.dtype))


def _which_cached(name: str) -> str | None:
    if name not in _WHICH_CACHE:
        _WHICH_CACHE[name] = shutil.which(name)
    return _WHICH_CACHE[name]


def clear_ocr_cache() -> None:
    """Drop cached backend-availability / glyph-template probes."""
    global _TEMPLATES_CACHE, _TEMPLATES_ERROR
    _WHICH_CACHE.clear()
    _TEMPLATES_CACHE = None
    _TEMPLATES_ERROR = None
    with _OCR_DEDUP_LOCK:
        _SETUP_CAND_CACHE.clear()
        _LABEL_MAP_CACHE.clear()
        _LABEL_BAND_CACHE.clear()


class OcrError(RuntimeError):
    """OCR failed (timeout, nonzero exit, bad/mismatched output, ...)."""


class OcrUnavailableError(OcrError):
    """No usable OCR backend / binary available."""


# --------------------------------------------------------------------------
# Backend 3: Windows WinRT via PowerShell (optional, Windows only)
# --------------------------------------------------------------------------

class WinRtOcr:
    """Batch OCR via the bundled ``ocr_winrt.ps1`` PowerShell helper."""

    def __init__(self, timeout_s: float = 8.0, powershell_path: str | None = None):
        self.timeout_s = float(timeout_s)
        self.powershell_path = powershell_path

    def _resolve_powershell(self) -> str:
        if self.powershell_path:
            return self.powershell_path
        if os.name != "nt":
            raise OcrUnavailableError("WinRT OCR is only available on Windows")
        found = shutil.which("powershell.exe") or shutil.which("powershell")
        if not found:
            raise OcrUnavailableError("powershell not found on PATH")
        return found

    def read_many(self, images: list[Image.Image]) -> list[str]:
        """OCR every image; returns one string per input, same order/length.

        Empty strings are allowed (blank/no text). Raises OcrError (or
        OcrUnavailableError) on any failure; never a raw subprocess error.
        An empty input list returns ``[]`` without spawning PowerShell.
        """
        if not images:
            return []
        powershell_path = self._resolve_powershell()
        script_path = Path(__file__).with_name("ocr_winrt.ps1")
        if not script_path.is_file():
            raise OcrUnavailableError(f"OCR helper script missing: {script_path}")

        with tempfile.TemporaryDirectory(prefix="flipper-ocr-") as tmp:
            tmpdir = Path(tmp)
            image_paths: list[str] = []
            try:
                for i, image in enumerate(images):
                    path = tmpdir / f"img_{i:03d}.png"
                    image.save(path, format="PNG")
                    image_paths.append(str(path))
            except OcrError:
                raise
            except Exception as exc:  # bad PIL image etc.
                raise OcrError(f"failed to write OCR input images: {exc}") from exc

            manifest_path = tmpdir / "manifest.json"
            output_path = tmpdir / "result.json"
            manifest_path.write_text(json.dumps(image_paths), encoding="utf-8")

            cmd = [
                powershell_path,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                "-ManifestPath",
                str(manifest_path),
                "-OutputPath",
                str(output_path),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as exc:
                raise OcrError(
                    f"OCR timed out after {self.timeout_s}s"
                ) from exc
            except FileNotFoundError as exc:
                raise OcrUnavailableError(
                    f"failed to launch PowerShell ({powershell_path}): {exc}"
                ) from exc
            except OSError as exc:
                raise OcrError(f"failed to launch PowerShell: {exc}") from exc

            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise OcrError(
                    f"OCR helper exited {proc.returncode}: {detail[:500]}"
                )

            if not output_path.is_file():
                raise OcrError("OCR helper produced no output file")
            try:
                data = json.loads(output_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise OcrError(f"malformed OCR output JSON: {exc}") from exc
            if not isinstance(data, list) or not all(
                isinstance(x, str) for x in data
            ):
                raise OcrError("OCR output is not a JSON array of strings")
            if len(data) != len(images):
                raise OcrError(
                    f"OCR result length {len(data)} != input count {len(images)}"
                )
            return list(data)


# --------------------------------------------------------------------------
# Backend 2: tesseract CLI (Linux standard, stdin/stdout)
# --------------------------------------------------------------------------

class TesseractOcr:
    """OCR via the ``tesseract`` system binary (PNG bytes on stdin)."""

    def __init__(self, timeout_s: float = 8.0, tesseract_path: str | None = None):
        self.timeout_s = float(timeout_s)
        self.tesseract_path = tesseract_path

    def _resolve_tesseract(self) -> str:
        if self.tesseract_path:
            return self.tesseract_path
        found = _which_cached("tesseract")
        if not found:
            raise OcrUnavailableError("tesseract not found on PATH")
        return found

    @property
    def available(self) -> bool:
        try:
            self._resolve_tesseract()
            return True
        except OcrUnavailableError:
            return False

    def read_many(self, images: list[Image.Image]) -> list[str]:
        """One tesseract invocation per image; same length/order guaranteed."""
        if not images:
            return []
        exe = self._resolve_tesseract()
        results: list[str] = []
        for image in images:
            try:
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                png_bytes = buf.getvalue()
            except Exception as exc:
                raise OcrError(f"failed to encode OCR input image: {exc}") from exc

            kwargs: dict = {
                "input": png_bytes,
                "capture_output": True,
                "timeout": self.timeout_s,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.run(
                    [exe, "stdin", "stdout", "--psm", "7"], **kwargs
                )
            except subprocess.TimeoutExpired as exc:
                raise OcrError(
                    f"tesseract timed out after {self.timeout_s}s"
                ) from exc
            except FileNotFoundError as exc:
                raise OcrUnavailableError(
                    f"failed to launch tesseract ({exe}): {exc}"
                ) from exc
            except OSError as exc:
                raise OcrError(f"failed to launch tesseract: {exc}") from exc

            if proc.returncode != 0:
                stderr = proc.stderr or b""
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", errors="replace")
                raise OcrError(
                    f"tesseract exited {proc.returncode}: {stderr.strip()[:500]}"
                )
            stdout = proc.stdout or b""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            results.append(stdout.strip())
        return results


# --------------------------------------------------------------------------
# Backend 1: pure-Python OSRS bitmap-font glyph matcher
# --------------------------------------------------------------------------

def _templates_from_data(data: dict, path: str) -> dict:
    """Build normalized glyph templates + a flat dot-product index."""
    canonical_h = int(data.get("canonical_height", 20))
    glyphs: dict[str, list[np.ndarray]] = {}
    raw_heights: dict[str, list[int]] = {}
    counts: dict[str, int] = {}
    for ch, variants in data.get("glyphs", {}).items():
        normed = []
        heights: list[int] = []
        seen = set()
        for rows in variants:
            bmp = np.array([[c == "1" for c in row] for row in rows], dtype=bool)
            if bmp.size == 0 or not bmp.any():
                continue
            norm = _normalize_glyph(bmp, canonical_h)
            key = norm.tobytes()
            if key not in seen:
                seen.add(key)
                normed.append(norm)
                heights.append(int(bmp.shape[0]))
        if normed:
            glyphs[ch] = normed
            raw_heights[ch] = heights
            counts[ch] = len(variants)
    if not glyphs:
        raise ValueError("template file contains no glyphs")
    # Cross-char duplicate removal: height normalization can make two
    # different chars' variants pixel-identical (e.g. a tall capital
    # harvested once under a lowercase label whose other variants are
    # all x-height). Such a duplicate ties the true char's score
    # exactly and forces a refusal. Drop a duplicate variant only when
    # its raw height is an outlier for its own char (far from that
    # char's median raw height) while another char's typical height
    # explains it; chars left with no variant are never emptied, and
    # duplicates typical for every char involved are kept (fail-closed
    # tie stands).
    median_raw_height = {
        ch: float(np.median(hs)) for ch, hs in raw_heights.items() if hs
    }

    def _trim_key(norm: np.ndarray) -> tuple:
        cols = np.where(norm.any(axis=0))[0]
        trimmed = norm[:, : int(cols.max()) + 1] if cols.size else norm
        return (trimmed.shape, trimmed.tobytes())

    _groups: dict[tuple, list[tuple[str, int]]] = {}
    for ch, normed in glyphs.items():
        for idx, norm in enumerate(normed):
            _groups.setdefault(_trim_key(norm), []).append((ch, idx))
    _drop: set[tuple[str, int]] = set()
    for _members in _groups.values():
        if len({ch for ch, _ in _members}) < 2:
            continue
        _scored = []
        for _ch, _idx in _members:
            _med = median_raw_height.get(_ch, 0.0)
            _dev = abs(raw_heights[_ch][_idx] - _med) / _med if _med else 0.0
            _scored.append((_dev, _ch, _idx))
        _best_dev = min(s[0] for s in _scored)
        for _dev, _ch, _idx in _scored:
            if _dev > _best_dev + 0.10 and len(glyphs[_ch]) > 1:
                _drop.add((_ch, _idx))
    if _drop:
        for ch in list(glyphs):
            _keep = [
                (n, h)
                for i, (n, h) in enumerate(zip(glyphs[ch], raw_heights[ch]))
                if (ch, i) not in _drop
            ]
            if _keep:
                glyphs[ch] = [n for n, _ in _keep]
                raw_heights[ch] = [h for _, h in _keep]
        median_raw_height = {
            ch: float(np.median(hs)) for ch, hs in raw_heights.items() if hs
        }
    # Flat index for fast Dice scoring: every variant padded to a common
    # (canonical_h x max_w) canvas, so one matrix-vector product scores all.
    chars = sorted(glyphs)
    flat: list[np.ndarray] = []
    flat_chars: list[str] = []
    max_w = 1
    for ch in chars:
        for var in glyphs[ch]:
            max_w = max(max_w, var.shape[1])
            flat.append(var)
            flat_chars.append(ch)
    matrix = np.zeros((len(flat), canonical_h * max_w), dtype=np.int32)
    for i, var in enumerate(flat):
        canvas = np.zeros((canonical_h, max_w), dtype=bool)
        canvas[:, : var.shape[1]] = var
        matrix[i] = canvas.ravel()
    return {
        "glyphs": glyphs,
        "counts": counts,
        "canonical_height": canonical_h,
        "charset": "".join(chars),
        "path": path,
        "index_chars": np.array(flat_chars),
        "index_matrix": matrix,
        "index_counts": matrix.sum(axis=1).astype(np.float64),
        "index_width": max_w,
        "median_raw_height": median_raw_height,
        "reference_height": (
            float(max(median_raw_height.values())) if median_raw_height else 1.0
        ),
    }


def _load_glyph_templates() -> dict | None:
    """Load (and cache) normalized glyph templates; None if unavailable.

    Additive real-frame variants live in ``glyph_extras.json`` beside the
    base pack (harvested from labeled live frames, never hand-edited) and
    are merged into the glyph map before indexing.  A missing/corrupt
    extras file is ignored so the original pack still loads."""
    global _TEMPLATES_CACHE, _TEMPLATES_ERROR
    if _TEMPLATES_CACHE is not None or _TEMPLATES_ERROR is not None:
        return _TEMPLATES_CACHE
    try:
        data = json.loads(_TEMPLATES_PATH.read_text(encoding="utf-8"))
        extras_path = _TEMPLATES_PATH.with_name("glyph_extras.json")
        if extras_path.exists():
            try:
                extras = json.loads(extras_path.read_text(encoding="utf-8"))
                glyphs = data.setdefault("glyphs", {})
                for ch, variants in (extras.get("glyphs") or {}).items():
                    if not isinstance(ch, str) or len(ch) != 1 or not isinstance(variants, list):
                        continue
                    bucket = glyphs.setdefault(ch, [])
                    base_keys = {json.dumps(v) for v in bucket if isinstance(v, list)}
                    for rows in variants:
                        if isinstance(rows, list) and rows and \
                                json.dumps(rows) not in base_keys:
                            bucket.append(rows)
                            base_keys.add(json.dumps(rows))
            except Exception:
                pass
        _TEMPLATES_CACHE = _templates_from_data(data, str(_TEMPLATES_PATH))
    except Exception as exc:  # missing/corrupt pack: glyph backend unavailable
        _TEMPLATES_ERROR = f"{type(exc).__name__}: {exc}"
        return None
    return _TEMPLATES_CACHE


def _normalize_glyph(bmp: np.ndarray, canonical_h: int) -> np.ndarray:
    """Resize a boolean glyph bitmap to canonical height, preserving aspect."""
    h, w = bmp.shape
    new_w = max(1, int(round(w * canonical_h / max(1, h))))
    img = Image.fromarray(
        np.where(bmp, 255, 0).astype(np.uint8), mode="L"
    ).resize((new_w, canonical_h), Image.Resampling.NEAREST)
    return np.asarray(img) > 127


def _segment_runs(mask: np.ndarray) -> list[dict]:
    """Column-run segmentation of a boolean foreground mask.

    Each run is one glyph candidate (multi-component glyphs such as 'i'
    share columns, so they stay together). Tiny specks (height < 3 or
    area < 3) are dropped as noise.
    """
    col_any = mask.any(axis=0)
    runs: list[dict] = []
    x = 0
    width = mask.shape[1]
    while x < width:
        if not col_any[x]:
            x += 1
            continue
        x1 = x
        while x1 < width and col_any[x1]:
            x1 += 1
        sub = mask[:, x:x1]
        rows = np.where(sub.any(axis=1))[0]
        bmp = sub[rows[0]: rows[-1] + 1, :]
        if bmp.shape[0] >= 3 and int(bmp.sum()) >= 3:
            runs.append({"x0": x, "x1": x1, "bmp": bmp})
        x = x1
    return runs


class GlyphTemplateOcr:
    """Template matcher over the harvested OSRS bitmap font (no binaries)."""

    # Per-glyph acceptance: strong best score, or clear margin over runner-up.
    MIN_SCORE = 0.80
    MIN_MARGIN = 0.05
    STRONG_SCORE = 0.93
    MAX_GLYPHS = 60

    def __init__(self, templates_path: str | Path | None = None):
        # templates_path is accepted for testability; the shipped pack is
        # loaded/cached module-wide when it is not given.
        self._templates_path = templates_path
        self._local_cache: dict | None = None

    def _templates(self) -> dict | None:
        if self._templates_path is not None:
            if self._local_cache is None:
                try:
                    data = json.loads(Path(self._templates_path).read_text(encoding="utf-8"))
                    self._local_cache = _templates_from_data(data, str(self._templates_path))
                except Exception:
                    self._local_cache = None
                    return None
            return self._local_cache
        return _load_glyph_templates()

    @property
    def available(self) -> bool:
        return self._templates() is not None

    def _match_glyph_candidates(
        self, bmp: np.ndarray, templates: dict
    ) -> list[tuple[str, float]] | None:
        """Per-char best Dice scores, best first, or None if glyph empty."""
        norm = _normalize_glyph(bmp, templates["canonical_height"])
        canvas = np.zeros(
            (templates["canonical_height"], templates["index_width"]), dtype=np.int32
        )
        w = min(norm.shape[1], templates["index_width"])
        canvas[:, :w] = norm[:, :w]
        flat = canvas.ravel()
        glyph_count = float(flat.sum())
        if glyph_count == 0:
            return None
        inter = templates["index_matrix"] @ flat
        scores = 2.0 * inter / (glyph_count + templates["index_counts"])
        per_char: list[tuple[str, float]] = []
        for ch in templates["charset"]:
            mask = templates["index_chars"] == ch
            if mask.any():
                per_char.append((ch, float(scores[mask].max())))
        if not per_char:
            return None
        per_char.sort(key=lambda kv: -kv[1])
        return per_char

    def _match_glyph(self, bmp: np.ndarray, templates: dict) -> tuple[str, float, float] | None:
        per_char = self._match_glyph_candidates(bmp, templates)
        if not per_char:
            return None
        best_char, best_score = per_char[0]
        second_score = per_char[1][1] if len(per_char) > 1 else -1.0
        return best_char, best_score, second_score

    def _height_disambiguate(self, bmp: np.ndarray, templates: dict, runs) -> str | None:
        """Resolve a near-tie between chars by glyph height in the line.

        Height normalization discards absolute size, so a cap-height
        capital and an x-height lowercase with a similar normalized
        shape can tie. The run's height relative to the tallest run
        in the line separates cap/ascender height (~1.0 of the line
        reference) from x-height (~0.6), using each char's median raw
        template height. Only a clear, unambiguous winner resolves
        the tie; otherwise None (the refusal stands, fail-closed)."""
        medians = templates.get("median_raw_height") or {}
        reference = float(templates.get("reference_height") or 0.0)
        if not medians or reference <= 0 or len(runs) < 2:
            return None
        per_char = self._match_glyph_candidates(bmp, templates)
        if not per_char:
            return None
        best_score = per_char[0][1]
        if best_score < self.MIN_SCORE:
            return None
        tied = [
            (ch, s)
            for ch, s in per_char
            if s >= best_score - 0.02 and s >= self.MIN_SCORE and ch in medians
        ]
        if len(tied) < 2:
            return None
        line_ref = max(r["bmp"].shape[0] for r in runs)
        if line_ref <= 0:
            return None
        run_ratio = bmp.shape[0] / line_ref
        scored = sorted(
            (abs(run_ratio - medians[ch] / reference), ch) for ch, _ in tied
        )
        (d0, winner), (d1, _) = scored[0], scored[1]
        if d0 <= 0.15 and d1 - d0 >= 0.20:
            return winner
        return None

    def read_mask(self, mask: np.ndarray) -> str | None:
        """Read a boolean foreground mask; None unless every glyph is confident."""
        templates = self._templates()
        if templates is None or mask is None or mask.size == 0:
            return None
        runs = _segment_runs(np.asarray(mask, dtype=bool))
        if not runs or len(runs) > self.MAX_GLYPHS:
            return None
        median_h = float(np.median([r["bmp"].shape[0] for r in runs]))
        space_threshold = max(6.0, 0.45 * median_h)
        out: list[str] = []
        prev_x1: int | None = None
        for run in runs:
            matched = self._match_glyph(run["bmp"], templates)
            if matched is None:
                return None
            ch, best, second = matched
            if best < self.MIN_SCORE or (
                best - second < self.MIN_MARGIN and best < self.STRONG_SCORE
            ):
                # A normalized-shape tie (e.g. capital vs x-height
                # lowercase) can still be resolved by the glyph's
                # height in the line; anything else stays refused.
                winner = (
                    self._height_disambiguate(run["bmp"], templates, runs)
                    if best >= self.MIN_SCORE
                    else None
                )
                if winner is None:
                    return None
                ch = winner
            if prev_x1 is not None and run["x0"] - prev_x1 >= space_threshold:
                out.append(" ")
            out.append(ch)
            prev_x1 = run["x1"]
        return "".join(out).strip() or None

    def read_setup_text(self, frame) -> str | None:
        """Glyph-read the setup-name ROI of a BGR/PIL/gray frame (or None)."""
        mask = _setup_foreground_mask(frame)
        return self.read_mask(mask)

    def read_search_text(self, frame, index: int) -> str | None:
        """Glyph-read one search-label cell (or None if not confident).

        Long labels wrap their " (g)"/" (t)"/" (Members)" suffix onto a
        second line inside the cell ROI (measured on
        buy_search_label_unresolved_20261224T161259_79233.png: "(g)" sits
        at y718-737 under "Adamant platelegs" at y697-715). Column-run
        segmentation over the full two-line mask merges the lines, so
        when the mask has >=2 confident row bands, join them with a
        space instead of trusting the merged read."""
        mask = _search_foreground_mask(frame, index)
        clusters = _mask_line_clusters(mask)
        if len(clusters) >= 2:
            texts = [self.read_mask(cluster) for cluster in clusters]
            if all(texts):
                return " ".join(texts)
        return self.read_mask(mask)

    def read_many(self, images: list[Image.Image]) -> list[str]:
        """Best-effort glyph read of arbitrary PIL images ("" if unconfident).

        Polarity is inferred from the image border, so both the black-on-
        white and white-on-black preprocessed recipes work at 1x or 3x.
        Multi-line images (e.g. the full setup ROI, which includes the
        next UI line) are tried line-band by line-band, top line first.
        """
        results: list[str] = []
        for image in images:
            text = None
            try:
                arr = np.asarray(image.convert("L"))
                border = np.concatenate([arr[0, :], arr[-1, :], arr[:, 0], arr[:, -1]])
                fg = arr < 128 if float(np.median(border)) >= 128 else arr > 128
                # Drop near-solid columns (scrollbar/borders) for banding.
                col_frac = fg.mean(axis=0) if fg.size else np.zeros(0)
                fg = fg.copy()
                fg[:, col_frac > 0.85] = False
                text = self.read_mask(fg)
                if text is None:
                    for band in _row_bands(fg):
                        text = self.read_mask(band)
                        if text is not None:
                            break
            except Exception:
                text = None
            results.append(text or "")
        return results


def _row_bands(mask: np.ndarray) -> list[np.ndarray]:
    """Split a mask into horizontal line bands separated by empty rows."""
    if mask.size == 0:
        return []
    row_any = mask.any(axis=1)
    bands: list[np.ndarray] = []
    start: int | None = None
    gap = 0
    min_gap = 2
    for y, has in enumerate(row_any):
        if has:
            if start is None:
                start = y
            gap = 0
            end = y
        elif start is not None:
            gap += 1
            if gap >= min_gap:
                bands.append(mask[start: end + 1, :])
                start = None
                gap = 0
    if start is not None:
        bands.append(mask[start: end + 1, :])
    return bands


def _mask_line_clusters(mask: np.ndarray) -> list[np.ndarray]:
    """Split a text mask into per-line sub-masks by component centroid.

    Wrapped search labels put " (g)"/" (t)" on a second line, but
    descenders ('p', 'g') and tall parens leave no fully-empty row
    between lines, so _row_bands cannot split them. Connected
    components clustered by centroid-y (largest centroid gap >= 8px
    splits) separate the lines cleanly. Returns [mask] when cv2 is
    unavailable or no split is found."""
    if mask is None or mask.size == 0 or not mask.any():
        return [mask]
    try:
        import cv2

        n, lab, stats, cent = cv2.connectedComponentsWithStats(
            mask.astype(np.uint8), connectivity=8)
    except Exception:
        return [mask]
    comps = []
    for i in range(1, n):
        if int(stats[i, cv2.CC_STAT_AREA]) >= 3:
            comps.append((i, float(cent[i][1])))
    if len(comps) < 4:
        return [mask]
    ys = sorted(c[1] for c in comps)
    best_gap, split_y = 0.0, None
    for a, b in zip(ys, ys[1:]):
        if b - a > best_gap:
            best_gap, split_y = b - a, (a + b) / 2.0
    if split_y is None or best_gap < 8.0:
        return [mask]
    out = []
    for want_hi in (False, True):
        sub = np.zeros_like(mask)
        for i, cy in comps:
            if (cy > split_y) == want_hi:
                sub[lab == i] = True
        # Non-component specks follow their nearest centroid side.
        rest = mask & ~sub if want_hi else None
        if sub.any():
            out.append(sub)
    return out if len(out) >= 2 else [mask]


def _setup_foreground_mask(frame) -> np.ndarray:
    """Bright setup-name glyphs on the name line (excludes next UI line)."""
    gray = _gray_crop(frame, SETUP_NAME_ROI)
    mask = (gray > 115).copy()
    mask[:8, :] = False
    mask[38:, :] = False  # second text line starts below the name line
    mask[:, 555:] = False  # scrollbar at the right edge of the ROI
    return mask


def _search_foreground_mask(frame, index: int) -> np.ndarray:
    """Dark search-label glyphs (dark text on the beige cell background)."""
    gray = _gray_crop(frame, search_label_region(index))
    return gray < 110


# --------------------------------------------------------------------------
# Composite dispatcher: glyph -> tesseract -> WinRT (Windows only)
# --------------------------------------------------------------------------

class CompositeOcr:
    """Default dispatcher implementing the glyph/tesseract/WinRT order."""

    def __init__(
        self,
        timeout_s: float = 8.0,
        *,
        tesseract_path: str | None = None,
        powershell_path: str | None = None,
        platform_name: str | None = None,
        use_glyph: bool = True,
        use_tesseract: bool = True,
        use_winrt: bool = True,
    ):
        self.timeout_s = float(timeout_s)
        self.tesseract_path = tesseract_path
        self.powershell_path = powershell_path
        self._platform_name = platform_name  # None -> os.name, read live
        self.use_glyph = use_glyph
        self.use_tesseract = use_tesseract
        self.use_winrt = use_winrt

    @property
    def _is_windows(self) -> bool:
        return (self._platform_name or os.name) == "nt"

    def read_many(self, images: list[Image.Image]) -> list[str]:
        if not images:
            return []
        results: list[str | None] = [None] * len(images)
        errors: list[OcrError] = []

        def remaining() -> list[int]:
            return [i for i, r in enumerate(results) if r is None]

        # 1) Glyph matcher (only fills in high-confidence reads).
        if self.use_glyph:
            try:
                glyph_texts = GlyphTemplateOcr().read_many(images)
                for i, text in enumerate(glyph_texts):
                    if text:
                        results[i] = text
            except Exception:
                pass

        # 2) Tesseract CLI.
        idx = remaining()
        if idx and self.use_tesseract:
            tesseract = TesseractOcr(timeout_s=self.timeout_s,
                                     tesseract_path=self.tesseract_path)
            if tesseract.available:
                try:
                    texts = tesseract.read_many([images[i] for i in idx])
                    for i, text in zip(idx, texts):
                        results[i] = text or ""
                except OcrError as exc:
                    errors.append(exc)

        # 3) WinRT (Windows only, never on the Linux deployment target).
        idx = remaining()
        if idx and self.use_winrt and self._is_windows:
            winrt = WinRtOcr(timeout_s=self.timeout_s,
                             powershell_path=self.powershell_path)
            try:
                texts = winrt.read_many([images[i] for i in idx])
                for i, text in zip(idx, texts):
                    results[i] = text or ""
            except OcrError as exc:
                errors.append(exc)

        idx = remaining()
        if idx:
            if errors:
                raise errors[-1]
            raise OcrUnavailableError(
                "no OCR backend available (glyph pack missing/unconfident, "
                "tesseract not found, WinRT not applicable on this platform)"
            )
        return [r or "" for r in results]


DefaultOcr = CompositeOcr


def default_ocr(timeout_s: float = 8.0) -> CompositeOcr:
    """The deployment default: glyph -> tesseract -> WinRT (Windows only)."""
    return CompositeOcr(timeout_s=timeout_s)


def ocr_backend_status() -> dict:
    """Diagnostics for docs/health checks: what OCR can this box use?"""
    templates = _load_glyph_templates()
    powershell = None
    if os.name == "nt":
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    return {
        "platform": os.name,
        "default_order": ["glyph", "tesseract", "winrt-windows-only"],
        "glyph": {
            "available": templates is not None,
            "path": str(_TEMPLATES_PATH),
            "error": _TEMPLATES_ERROR,
            "charset": templates["charset"] if templates else "",
            "glyph_count": len(templates["glyphs"]) if templates else 0,
            "variant_counts": templates["counts"] if templates else {},
        },
        "tesseract": {
            "available": _which_cached("tesseract") is not None,
            "path": _which_cached("tesseract"),
        },
        "winrt": {
            "available": os.name == "nt" and powershell is not None,
            "platform_ok": os.name == "nt",
            "powershell_path": powershell,
        },
    }


def any_ocr_available() -> bool:
    status = ocr_backend_status()
    return bool(
        status["glyph"]["available"]
        or status["tesseract"]["available"]
        or status["winrt"]["available"]
    )


# --------------------------------------------------------------------------
# Frame handling / preprocessing
# --------------------------------------------------------------------------

def _validate_box(frame, box) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = (int(v) for v in box)
    if isinstance(frame, Image.Image):
        w, h = frame.size
    elif isinstance(frame, np.ndarray):
        if frame.ndim not in (2, 3):
            raise ValueError(f"frame must be 2D or 3D array, got shape {frame.shape}")
        h, w = frame.shape[0], frame.shape[1]
    else:
        raise ValueError(f"unsupported frame type: {type(frame).__name__}")
    if x1 < 0 or y1 < 0 or x2 > w or y2 > h or x2 <= x1 or y2 <= y1:
        raise ValueError(f"ROI {box} does not fit frame {w}x{h}")
    return x1, y1, x2, y2


def _gray_crop(frame, box) -> np.ndarray:
    """Crop ``box`` and return a 2D uint8 luminance array.

    Accepts a PIL image, a 2D gray numpy array, or a BGR/BGRA numpy array.
    """
    x1, y1, x2, y2 = _validate_box(frame, box)
    if isinstance(frame, Image.Image):
        return np.asarray(frame.crop((x1, y1, x2, y2)).convert("L"))
    crop = frame[y1:y2, x1:x2]
    if crop.ndim == 2:
        return crop if crop.dtype == np.uint8 else crop.astype(np.uint8)
    if crop.shape[2] == 1:
        gray = crop[:, :, 0]
        return gray if gray.dtype == np.uint8 else gray.astype(np.uint8)
    if crop.shape[2] not in (3, 4):
        raise ValueError(f"unsupported channel count {crop.shape[2]}")
    try:
        import cv2

        code = cv2.COLOR_BGR2GRAY if crop.shape[2] == 3 else cv2.COLOR_BGRA2GRAY
        return cv2.cvtColor(crop, code)
    except Exception:
        bgr = crop[:, :, :3].astype(np.int32)
        gray = (114 * bgr[:, :, 0] + 587 * bgr[:, :, 1] + 299 * bgr[:, :, 2]) // 1000
        return np.clip(gray, 0, 255).astype(np.uint8)


def _rgb_crop(frame, box) -> Image.Image:
    """Crop ``box`` and return an RGB PIL image (numpy frames are BGR)."""
    x1, y1, x2, y2 = _validate_box(frame, box)
    if isinstance(frame, Image.Image):
        return frame.crop((x1, y1, x2, y2)).convert("RGB")
    crop = frame[y1:y2, x1:x2]
    if crop.ndim == 2:
        return Image.fromarray(
            crop if crop.dtype == np.uint8 else crop.astype(np.uint8), mode="L"
        ).convert("RGB")
    if crop.shape[2] == 1:
        gray = crop[:, :, 0]
        return Image.fromarray(
            gray if gray.dtype == np.uint8 else gray.astype(np.uint8), mode="L"
        ).convert("RGB")
    if crop.shape[2] not in (3, 4):
        raise ValueError(f"unsupported channel count {crop.shape[2]}")
    try:
        import cv2

        code = cv2.COLOR_BGR2RGB if crop.shape[2] == 3 else cv2.COLOR_BGRA2RGB
        rgb = cv2.cvtColor(crop, code)
    except Exception:
        rgb = crop[:, :, 2::-1]  # BGR(A) -> RGB, drop alpha if present
    return Image.fromarray(np.ascontiguousarray(rgb))


def _upscale3_bordered(binary: np.ndarray, *, border_fill: int) -> Image.Image:
    img = Image.fromarray(binary, mode="L")
    img = img.resize((img.width * 3, img.height * 3), Image.Resampling.LANCZOS)
    return ImageOps.expand(img, border=40, fill=border_fill)


def _setup_name_line_mask(gray: np.ndarray) -> np.ndarray:
    """Boolean mask of the name line inside a ``SETUP_NAME_ROI`` gray crop.

    Excludes the blank top margin, the next UI line below (rows >= 38)
    and the right-edge scrollbar (cols >= 555), identical to
    :func:`_setup_foreground_mask` but operating on a pre-cropped gray
    image so tight-crop preprocessing can reuse it."""
    mask = (gray > 115).copy()
    if mask.size == 0:
        return mask
    mask[:8, :] = False
    mask[38:, :] = False
    mask[:, 555:] = False
    return mask


def _setup_name_tight_gray(frame) -> np.ndarray:
    """Gray crop of ``SETUP_NAME_ROI`` trimmed to the actual name-line
    glyph bounding box (+3px padding).

    The raw ROI's lower rows contain fragments of the next UI line
    ("..."), which made external OCR append garbage or misread the name
    (live 2026-12-26: Emerald/Maple/Death setup-name frames all read
    exactly once the second line was cropped away).  Frames with no
    readable name-line ink keep the full ROI (unchanged legacy shape)."""
    gray = _gray_crop(frame, SETUP_NAME_ROI)
    mask = _setup_name_line_mask(gray)
    if not mask.any():
        return gray
    ys, xs = np.where(mask)
    pad = 3
    y1 = max(0, int(ys.min()) - pad)
    y2 = min(gray.shape[0], int(ys.max()) + pad + 1)
    x1 = max(0, int(xs.min()) - pad)
    x2 = min(gray.shape[1], int(xs.max()) + pad + 1)
    if y2 <= y1 or x2 <= x1:
        return gray
    return gray[y1:y2, x1:x2]


def preprocess_setup_name_primary(frame) -> Image.Image:
    """Dark text on white: tight name line grayscale; 3x Lanczos; white border.

    Grayscale (not hard-binarized) tight crops are what WinRT reads
    reliably across real frames (Maple longbow / Death rune / Emerald
    amulet 2026-12-26); the binary recipe misread the M as H."""
    gray = _setup_name_tight_gray(frame)
    return _upscale3_bordered(gray, border_fill=255)


def preprocess_setup_name_secondary(frame) -> Image.Image:
    """White text on black full ROI (legacy recipe).

    Kept as the second ensemble member: for some shipped frames the
    full-ROI binary recipe reads a capital letter the tight grayscale
    recipe misreads ("Ancient mitre (Members)" -> "ftncient ..."), while
    tight grayscale wins on the 2026-12-26 live frames (Maple/Death).
    Exact normalized matching across both candidates stays required."""
    gray = _gray_crop(frame, SETUP_NAME_ROI)
    binary = np.where(gray > 115, 255, 0).astype(np.uint8)
    return _upscale3_bordered(binary, border_fill=0)


def search_label_region(index: int) -> tuple[int, int, int, int]:
    """Frame ROI (x1,y1,x2,y2) of search-result label ``index`` (0..5).

    Right bound is cx+248 (measured 2026-12-24 on
    buy_search_label_unresolved_20261224T161259_79233.png): long labels
    ("Adamant platelegs (g)") end at cx+229..cx+245, past the old cx+222
    bound, which truncated the final glyph and could make a wrapped
    variant label read as the plain name. cx+248 still clears the next
    cell's icon (next icon sprite starts ~cx+271) and the chatbox edge.
    Labels that exceed the cell width wrap the " (g)"/" (t)"/" (Members)"
    suffix onto a second line inside the same ROI y-band."""
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < 6:
        raise ValueError(f"search label index must be int in [0,6), got {index!r}")
    col, row = index % 3, index // 3
    cx = _SEARCH_ICON_CX[col]
    y1, y2 = _SEARCH_Y[row]
    return (cx + 32, y1, cx + 248, y2)


def preprocess_search_label(frame, index: int) -> Image.Image:
    """Colour crop of the search label ROI, upscaled 3x Lanczos, unpadded."""
    box = search_label_region(index)
    img = _rgb_crop(frame, box)
    return img.resize((img.width * 3, img.height * 3), Image.Resampling.LANCZOS)


# --------------------------------------------------------------------------
# Name normalization / matching
# --------------------------------------------------------------------------

def normalize_item_name(text: str | None) -> str:
    """Casefold; collapse runs of non-alphanumeric chars to single spaces."""
    if not text:
        return ""
    collapsed = "".join(ch if ch.isalnum() else " " for ch in str(text).casefold())
    return " ".join(collapsed.split())


def _strip_members_suffix(normalized: str) -> str:
    suffix = " members"
    if normalized.endswith(suffix):
        stripped = normalized[: -len(suffix)].strip()
        if stripped:
            return stripped
    return normalized


def names_match(observed: str | None, expected: str | None) -> bool:
    """Normalized exact equality, tolerating GE's trailing ``(Members)``.

    Both sides must be non-empty after normalization (``""`` never matches).
    The `` members`` suffix is stripped from either side only for the second
    comparison, after exact equality fails.
    """
    obs = normalize_item_name(observed)
    exp = normalize_item_name(expected)
    if not obs or not exp:
        return False
    if obs == exp:
        return True
    return _strip_members_suffix(obs) == _strip_members_suffix(exp)


_CONFUSABLE_PAIRS = frozenset({
    frozenset({"u", "o"}), frozenset({"l", "t"}),
    frozenset({"l", "i"}), frozenset({"c", "e"}),
})


def confusable_name_match(observed: str | None, expected: str | None) -> bool:
    """Strict 1-char-substitution OCR fallback (never general fuzzy).

    All required: parenthesized suffix groups identical char-for-char
    (``(u)``/``(4)`` never fuzz) after stripping a trailing ``(Members)``
    exactly as :func:`names_match` tolerates it; cores (parens removed,
    normalized like :func:`names_match`) non-empty, expected length >= 6,
    equal token counts, equal lengths, EXACTLY ONE differing index, both
    differing chars ASCII a-z, and the pair in {u/o, l/t, l/i, c/e}.
    Insertions/deletions/digits/punctuation diffs never pass."""
    if not observed or not expected:
        return False
    obs_raw, exp_raw = str(observed), str(expected)

    def _strip_members_paren(s: str) -> str:
        return re.sub(r"\(\s*Members\s*\)\s*$", "", s.strip(), flags=re.IGNORECASE)

    obs_raw, exp_raw = _strip_members_paren(obs_raw), _strip_members_paren(exp_raw)
    paren_re = re.compile(r"\(([^()]*)\)")
    if paren_re.findall(obs_raw) != paren_re.findall(exp_raw):
        return False
    core_obs = normalize_item_name(paren_re.sub(" ", obs_raw))
    core_exp = normalize_item_name(_strip_members_suffix(
        paren_re.sub(" ", exp_raw)))
    core_obs = _strip_members_suffix(core_obs)
    if not core_obs or not core_exp or len(core_exp) < 6:
        return False
    if len(core_obs.split()) != len(core_exp.split()):
        return False
    # WinRT sometimes reads the leading capital "A" glyph as "ft"
    # (observed live: "Adamant 2h sword" -> "ftdamant 2h sword",
    # "Adamantite bar" -> "ftdamantite bar").  Accept ONLY that exact
    # leading substitution (rest of the normalized name identical);
    # this still requires the second fresh-frame confirmation in
    # GEClient._setup_name_gate before Confirm.
    if (core_obs.startswith("ft") and core_exp.startswith("a")
            and core_obs[2:] == core_exp[1:]):
        return True
    if len(core_obs) != len(core_exp):
        return False
    diffs = [i for i, (a, b) in enumerate(zip(core_obs, core_exp)) if a != b]
    if len(diffs) != 1:
        return False
    i = diffs[0]
    a, b = core_obs[i], core_exp[i]
    if not ("a" <= a <= "z" and "a" <= b <= "z"):
        return False
    return frozenset({a, b}) in _CONFUSABLE_PAIRS


# --------------------------------------------------------------------------
# High-level helpers
# --------------------------------------------------------------------------

def _validate_indices(indices) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for idx in indices:
        search_label_region(idx)  # raises ValueError for invalid index
        if idx not in seen:
            seen.add(idx)
            out.append(idx)
    return out


def _external_read_many(images: list[Image.Image], ocr) -> list[str]:
    texts = (ocr or default_ocr()).read_many(images)
    if len(texts) != len(images):
        raise OcrError(f"OCR result length {len(texts)} != input count {len(images)}")
    return list(texts)


def read_setup_item_name_candidates(frame, ocr=None) -> list[str]:
    """OCR the setup name; non-empty candidates, in order.

    Default flow (``ocr is None``): glyph matcher on the 1x frame mask
    first, then the composite (tesseract/WinRT) on the two calibrated
    preprocessed recipes. An injected ``ocr`` receives both preprocessed
    images in ONE ``read_many`` call (mock-friendly). Raises ValueError
    for an invalid frame; OcrError propagates.
    """
    if ocr is not None:
        images = [preprocess_setup_name_primary(frame), preprocess_setup_name_secondary(frame)]
        texts = _external_read_many(images, ocr)
        return [t.strip() for t in texts if t and t.strip()]

    glyph_text = GlyphTemplateOcr().read_setup_text(frame)  # may raise ValueError
    if glyph_text:
        return [glyph_text]
    images = [preprocess_setup_name_primary(frame), preprocess_setup_name_secondary(frame)]
    texts = _external_read_many(images, None)
    return [t.strip() for t in texts if t and t.strip()]


def setup_name_matches(frame, expected_name, ocr=None,
                       confusable: bool = False) -> tuple[bool, str]:
    """Fail-closed setup-name check. Never raises for OCR/frame problems.

    Returns ``(True, detail)`` if any candidate exactly matches (normalized,
    Members-tolerant) a non-empty ``expected_name``; otherwise
    ``(False, detail)`` including the observed candidates / failure reason.
    With ``confusable=True`` (GE setup gate only), a candidate passing
    :func:`confusable_name_match` also passes; default exact-only.
    """
    if not normalize_item_name(expected_name):
        return (False, "expected item name is empty")
    # Per-frame dedup: identical frame pixels reuse the extracted
    # candidates (and lazily the external-fallback list); matching
    # below is applied fresh per call, so acceptance is unchanged.
    try:
        _ckey = _roi_key(frame, SETUP_NAME_ROI, ocr)
    except Exception:
        _ckey = None
    _entry = None
    if _ckey is not None:
        with _OCR_DEDUP_LOCK:
            _hit = _SETUP_CAND_CACHE.get(_ckey)
            # Identity-checked: the SAME frame object (kept alive by a
            # strong ref in the entry, so its id cannot be recycled)
            # reuses extraction; a different object with identical
            # pixels recomputes. This is exactly the gate's
            # exact->confusable double-call on one grab.
            if _hit is not None and _hit[0] is frame:
                _entry = _hit
                _SETUP_CAND_CACHE.move_to_end(_ckey)
    try:
        if _entry is not None:
            candidates = list(_entry[1])
        else:
            candidates = read_setup_item_name_candidates(frame, ocr=ocr)
            if _ckey is not None:
                _entry = [frame, list(candidates), None]
                with _OCR_DEDUP_LOCK:
                    # max 4 strong frame refs (bounded memory)
                    _cache_put(_SETUP_CAND_CACHE, _ckey, _entry, maxlen=4)
    except OcrError as exc:
        return (False, f"OCR unavailable: {exc}")
    except Exception as exc:  # invalid frame geometry/type etc.
        return (False, f"invalid frame: {exc}")
    for cand in candidates:
        if names_match(cand, expected_name):
            return (True, f"matched {expected_name!r} against candidates {candidates!r}")
    if ocr is None:
        # Glyph-first flow produced a confident-but-non-matching (possibly
        # partial) candidate. Before declaring a mismatch, give the
        # external backends (tesseract -> WinRT on Windows) a chance to
        # positively match the expected name; acceptance still requires
        # an exact normalized match from some backend, so a wrong item
        # (glyph "Bones" vs expected "Monkey bones") stays refused when
        # every backend reads the same wrong label. Fail-closed: any
        # backend error here just leaves the mismatch standing.
        if _entry is not None and _entry[2] is not None:
            seen = list(_entry[2])
            for cand in seen:
                if names_match(cand, expected_name):
                    return (True, f"matched {expected_name!r} via external "
                            f"backend fallback; candidates {candidates + seen!r}")
            candidates = candidates + [c for c in seen if c not in candidates]
            glyph_text = None  # cached seen already merged; skip recompute
        else:
            try:
                glyph_text = GlyphTemplateOcr().read_setup_text(frame)
            except Exception:
                glyph_text = None
        if glyph_text:
            try:
                images = [preprocess_setup_name_primary(frame),
                          preprocess_setup_name_secondary(frame)]
                extra = _external_read_many(images, CompositeOcr(use_glyph=False))
            except Exception:
                extra = []
            seen = [c for c in extra if c and c.strip()]
            if _entry is not None:
                _entry[2] = list(seen)
            for cand in seen:
                if names_match(cand, expected_name):
                    return (True, f"matched {expected_name!r} via external "
                            f"backend fallback; candidates {candidates + seen!r}")
            candidates = candidates + [c for c in seen if c not in candidates]
    if confusable:
        for cand in candidates:
            if confusable_name_match(cand, expected_name):
                return (True, f"fuzzy-confusable match {expected_name!r} "
                        f"against candidates {candidates!r}")
    return (False, f"no match for {expected_name!r}; observed candidates {candidates!r}")


def read_search_label_map(frame, indices=None, ocr=None) -> dict[int, str]:
    """OCR the requested search labels -> ``{index: raw_text}``.

    Default flow (``ocr is None``): glyph matcher per cell first, one
    composite batch for the unconfident remainder. An injected ``ocr``
    receives one batch of all requested cells. ``indices=None`` defaults
    to all six cells. Invalid indices raise ValueError; OcrError propagates.
    """
    chosen = list(range(6)) if indices is None else _validate_indices(indices)
    if not chosen:
        return {}
    _mkey = None
    if ocr is None:  # injected-ocr calls are never cached (see _roi_key)
        try:
            _h = hashlib.sha1()
            for _idx in chosen:
                _x1, _y1, _x2, _y2 = search_label_region(_idx)
                _crop = np.asarray(frame)[_y1:_y2, _x1:_x2]
                _h.update(str(_crop.shape).encode())
                _h.update(_crop.tobytes())
            # Pixel-digest key only (no id(frame)): a fresh grab of an
            # unchanged search screen ~0.4s later must hit the memo
            # instead of re-running external OCR on identical pixels.
            _mkey = (_h.hexdigest(), tuple(chosen))
        except Exception:
            _mkey = None
    if _mkey is not None:
        with _OCR_DEDUP_LOCK:
            _hit = _LABEL_MAP_CACHE.get(_mkey)
            if _hit is not None:
                _LABEL_MAP_CACHE.move_to_end(_mkey)
                return dict(_hit)
    if ocr is not None:
        images = [preprocess_search_label(frame, idx) for idx in chosen]
        texts = _external_read_many(images, ocr)
        _out = {idx: (text or "") for idx, text in zip(chosen, texts)}
        if _mkey is not None:
            with _OCR_DEDUP_LOCK:
                _cache_put(_LABEL_MAP_CACHE, _mkey, dict(_out))
        return _out

    glyph = GlyphTemplateOcr()
    result: dict[int, str] = {}
    fallback: list[int] = []
    for idx in chosen:
        text = glyph.read_search_text(frame, idx)  # may raise ValueError
        if text:
            result[idx] = text
        else:
            # A blank cell glyph-reads as None just like an unknown one;
            # only spend an external OCR call when the cell has any ink.
            if _search_foreground_mask(frame, idx).any():
                fallback.append(idx)
            else:
                result[idx] = ""
    if fallback:
        images = [preprocess_search_label(frame, idx) for idx in fallback]
        texts = _external_read_many(images, None)
        for idx, text in zip(fallback, texts):
            result[idx] = text or ""
    _out = {idx: result[idx] for idx in chosen}
    if _mkey is not None:
        with _OCR_DEDUP_LOCK:
            _cache_put(_LABEL_MAP_CACHE, _mkey, dict(_out))
    return _out


def _search_label_band_text(frame, index: int, ocr=None) -> str:
    """External-OCR read of one search cell, line cluster by line
    cluster, joined with spaces. Whole-cell external reads can miss a
    wrapped second line (" (g)"/" (t)"), which would let a variant
    label masquerade as the plain name; per-line crops force the
    suffix line to be read (or explicitly fail)."""
    box = search_label_region(index)
    _bkey = None
    if ocr is None:  # injected-ocr calls are never cached (see _roi_key)
        try:
            _x1, _y1, _x2, _y2 = box
            _crop = np.asarray(frame)[_y1:_y2, _x1:_x2]
            # Pixel-digest key only (no id(frame)): identical cell
            # pixels on a later grab reuse the band read exactly.
            _bkey = (hashlib.sha1(_crop.tobytes()).hexdigest(),
                     tuple(_crop.shape), int(index))
        except Exception:
            _bkey = None
    if _bkey is not None:
        with _OCR_DEDUP_LOCK:
            _hit = _LABEL_BAND_CACHE.get(_bkey)
            if _hit is not None:
                _LABEL_BAND_CACHE.move_to_end(_bkey)
                return _hit
    mask = _search_foreground_mask(frame, index)
    images = []
    for cluster in _mask_line_clusters(mask):
        rows = np.where(cluster.any(axis=1))[0]
        cols = np.where(cluster.any(axis=0))[0]
        if not len(rows) or not len(cols):
            continue
        x1 = max(box[0], box[0] + int(cols[0]) - 4)
        y1 = max(box[1], box[1] + int(rows[0]) - 4)
        x2 = min(box[2], box[0] + int(cols[-1]) + 5)
        y2 = min(box[3], box[1] + int(rows[-1]) + 5)
        if x2 <= x1 or y2 <= y1:
            continue
        img = _rgb_crop(frame, (x1, y1, x2, y2))
        images.append(img.resize((img.width * 3, img.height * 3),
                                 Image.Resampling.LANCZOS))
    if not images:
        if _bkey is not None:
            with _OCR_DEDUP_LOCK:
                _cache_put(_LABEL_BAND_CACHE, _bkey, "")
        return ""
    backend = ocr if ocr is not None else CompositeOcr(use_glyph=False)
    texts = _external_read_many(images, backend)
    _out = " ".join(t.strip() for t in texts if t and t.strip())
    if _bkey is not None:
        with _OCR_DEDUP_LOCK:
            _cache_put(_LABEL_BAND_CACHE, _bkey, _out)
    return _out


def find_label_matches(frame, expected_name, indices, ocr=None) -> list[int]:
    """Sorted indices whose label exactly matches ``expected_name``.

    Fail-closed shortlist helper: returns ``[]`` on OCR/frame errors (unlike
    :func:`read_search_label_map`, which propagates OcrError). Invalid
    candidate indices still raise ValueError.

    Stage 1 is the usual glyph/composite whole-cell read. When it does
    not yield exactly one match, stage 2 re-reads each candidate cell
    line-cluster by line-cluster with the external backend, so a
    wrapped " (g)"/" (t)"/" (Members)" suffix line is read explicitly
    instead of being dropped (which would make a variant label match
    the plain expected name). Stage 2 never invents a match: it only
    returns cells whose joined per-line text exactly matches."""
    chosen = _validate_indices(indices)
    if not normalize_item_name(expected_name):
        return []
    try:
        label_map = read_search_label_map(frame, indices=chosen, ocr=ocr)
    except Exception:
        label_map = {}
    matches = sorted(
        idx for idx, text in label_map.items() if text.strip() and names_match(text, expected_name)
    )
    if len(matches) == 1:
        return matches
    try:
        stage2 = []
        for idx in chosen:
            # No-ink cells cannot match a non-empty expected name
            # (their band text is ""), so skip the external call;
            # identical semantics, fewer Tesseract invocations.
            try:
                if not _search_foreground_mask(frame, idx).any():
                    continue
            except Exception:
                pass
            if names_match(_search_label_band_text(frame, idx, ocr), expected_name):
                stage2.append(idx)
    except Exception:
        return matches
    return sorted(stage2)
