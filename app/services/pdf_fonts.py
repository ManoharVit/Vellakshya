"""Resolve safe PDF fonts for style-preserving edits without network access."""

from __future__ import annotations

import hashlib
import io
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

import pymupdf as fitz
from fontTools.ttLib import TTFont, TTLibError, newTable
from fontTools.ttLib.tables._c_m_a_p import CmapSubtable


class OriginalFontError(ValueError):
    """An exact original font cannot safely encode the requested replacement."""


_MAX_FONT_BYTES = 32 * 1024 * 1024
_MAX_FONT_FILES = 20_000
_FONT_SUFFIXES = {".otf", ".ttf"}
_BUNDLED_FONT_DIR = Path(__file__).resolve().parents[1] / "assets" / "pdf-fonts"


def _name(value):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^[A-Z]{6}\+", "", value or "").casefold())


def _table_names(table):
    values: dict[int, set[str]] = {}
    for item in table["name"].names:
        if item.nameID not in (1, 2, 4, 6, 16, 17):
            continue
        try:
            value = item.toUnicode().strip()
        except (UnicodeError, AttributeError):
            continue
        if value:
            values.setdefault(item.nameID, set()).add(value)
    return values


def _font_aliases(buffer, basename="", font=None):
    """Return exact face aliases; family-only aliases are limited to regular faces."""
    aliases = {_name(basename), _name(font.name) if font else ""}
    if buffer:
        try:
            with TTFont(io.BytesIO(buffer), lazy=True) as table:
                values = _table_names(table)
                for name_id in (4, 6):
                    aliases.update(_name(value) for value in values.get(name_id, ()))
                families = values.get(16) or values.get(1) or set()
                styles = values.get(17) or values.get(2) or {"Regular"}
                aliases.update(_name(family + style) for family in families for style in styles)
                if any(_name(style) in {"", "regular", "roman", "normal"} for style in styles):
                    aliases.update(_name(family) for family in families)
        except (TTLibError, KeyError, UnicodeError, OSError):
            pass
    aliases.discard("")
    return aliases


def _covers(font, text):
    return all(char in "\n\r\t" or font.has_glyph(ord(char), fallback=False) for char in text)


def _restore_cmap(buffer, traces, aliases):
    """Restore only Unicode-to-GID pairs witnessed in the PDF, retaining glyph order."""
    with TTFont(io.BytesIO(buffer), recalcBBoxes=False, recalcTimestamp=False) as table:
        glyphs = table.getGlyphOrder()
        cmap = dict(table.getBestCmap() or {})
        observed = {}
        for trace in traces:
            if _name(trace["font"]) not in aliases:
                continue
            chars = trace["chars"]
            for index, (codepoint, gid, _, _) in enumerate(chars):
                if index + 1 < len(chars) and chars[index + 1][1] == -1:
                    continue
                if not 0 < codepoint <= 0x10FFFF or not 0 < gid < len(glyphs):
                    continue
                if codepoint in observed and observed[codepoint] != glyphs[gid]:
                    raise OriginalFontError("The original font has ambiguous character mappings.")
                observed[codepoint] = glyphs[gid]
        cmap.update(observed)
        if not cmap:
            raise OriginalFontError("The original font has no reusable character mapping.")
        table["cmap"] = newTable("cmap")
        table["cmap"].tableVersion = 0
        subtable = CmapSubtable.newSubtable(12)
        subtable.platformID = 3
        subtable.platEncID = 10
        subtable.language = 0
        subtable.cmap = cmap
        table["cmap"].tables = [subtable]
        output = io.BytesIO()
        table.save(output)
        return output.getvalue()


def _font_roots():
    """Return configured, bundled, then system roots in deterministic priority order."""
    roots: list[tuple[int, str]] = []
    for value in os.getenv("PDF_FONT_DIRS", "").split(os.pathsep):
        if value.strip():
            roots.append((0, str(Path(value).expanduser())))
    roots.append((1, str(_BUNDLED_FONT_DIR)))

    home = Path.home()
    if sys.platform == "darwin":
        system = [
            home / "Library/Fonts",
            Path("/Library/Fonts"),
            Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"),
        ]
    elif os.name == "nt":
        system = [
            Path(os.getenv("WINDIR", r"C:\Windows")) / "Fonts",
            Path(os.getenv("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts",
        ]
    else:
        system = [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            home / ".local/share/fonts",
            home / ".fonts",
        ]
    roots.extend((2, str(path)) for path in system)

    seen = set()
    return tuple(item for item in roots if not (item[1] in seen or seen.add(item[1])))


@lru_cache(maxsize=8)
def _font_index(roots):
    """Index exact face names while bounding traversal and parser resource use."""
    index: dict[str, list[tuple[int, str, str]]] = {}
    seen_paths = set()
    examined = 0
    for priority, root_value in roots:
        root = Path(root_value)
        if not root.is_dir():
            continue
        try:
            paths = sorted(root.rglob("*"))
        except OSError:
            continue
        for path in paths:
            if examined >= _MAX_FONT_FILES:
                return {key: tuple(value) for key, value in index.items()}
            if path.suffix.casefold() not in _FONT_SUFFIXES or not path.is_file():
                continue
            examined += 1
            try:
                resolved = str(path.resolve())
                if resolved in seen_paths or not 0 < path.stat().st_size <= _MAX_FONT_BYTES:
                    continue
                buffer = path.read_bytes()
                with TTFont(io.BytesIO(buffer), lazy=True) as table:
                    aliases = _font_aliases(buffer)
                    if not aliases or table.reader is None:
                        continue
            except (TTLibError, KeyError, UnicodeError, OSError, ValueError):
                continue
            seen_paths.add(resolved)
            digest = hashlib.sha256(buffer).hexdigest()
            for alias in aliases:
                index.setdefault(alias, []).append((priority, resolved, digest))
    return {key: tuple(value) for key, value in index.items()}


def clear_font_cache():
    """Clear the font directory cache after an administrator changes installed fonts."""
    _font_index.cache_clear()


def _external_font(key, text):
    entries = _font_index(_font_roots()).get(key, ())
    if not entries:
        return None
    best_priority = min(entry[0] for entry in entries)
    candidates = {}
    for priority, path, digest in entries:
        if priority != best_priority:
            continue
        try:
            buffer = Path(path).read_bytes()
            font = fitz.Font(fontbuffer=buffer)
        except (OSError, RuntimeError, ValueError):
            continue
        if _covers(font, text):
            candidates[digest] = (buffer, font, path)
    if len(candidates) > 1:
        raise OriginalFontError(
            "More than one installed font matches the original face. "
            "Remove the duplicate or place the intended face first in PDF_FONT_DIRS."
        )
    return next(iter(candidates.values()), None)


def _compatible_alias(key):
    """Map only documented metric-compatible families, preserving weight and slant."""
    families = (
        (("arialmt", "arial"), "liberationsans"),
        (("timesnewromanpsmt", "timesnewromanps", "timesnewroman"), "liberationserif"),
        (("couriernewpsmt", "couriernewps", "couriernew"), "liberationmono"),
        (("calibri",), "carlito"),
        (("cambria",), "caladea"),
    )
    accepted = {
        "",
        "regular",
        "roman",
        "normal",
        "bold",
        "italic",
        "oblique",
        "bolditalic",
        "boldoblique",
        "italicbold",
        "obliquebold",
    }
    for sources, target in families:
        for source in sources:
            if not key.startswith(source):
                continue
            suffix = key[len(source) :].replace("ps", "").replace("mt", "")
            if suffix not in accepted:
                continue
            bold = "bold" in suffix
            italic = "italic" in suffix or "oblique" in suffix
            if bold and italic:
                return target + "bolditalic"
            if bold:
                return target + "bold"
            if italic:
                return target + "italic"
            return target
    return None


def _trace_for_span(traces, span):
    """Find the text trace that rendered a selected extraction span."""
    try:
        span_rect = fitz.Rect(span["bbox"])
        span_size = float(span.get("size", 0))
    except (KeyError, TypeError, ValueError):
        return None
    key = _name(span.get("font", ""))
    ranked = []
    for trace in traces:
        if _name(trace.get("font", "")) != key:
            continue
        if span_size and abs(float(trace.get("size", 0)) - span_size) > 0.25:
            continue
        trace_rect = fitz.Rect(trace.get("bbox", (0, 0, 0, 0)))
        overlap = span_rect & trace_rect
        area = overlap.get_area() if overlap.is_valid else 0.0
        if area > 0:
            ranked.append((area, trace))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    if len(ranked) > 1 and abs(ranked[0][0] - ranked[1][0]) < 0.01:
        return None
    return ranked[0][1]


def _trace_glyph_match(buffer, trace):
    """Return whether a font's Unicode cmap agrees with observed trace glyph IDs."""
    if not trace:
        return None
    try:
        with TTFont(io.BytesIO(buffer), lazy=True) as table:
            cmap = table.getBestCmap() or {}
            glyph_order = table.getGlyphOrder()
            checked = 0
            for codepoint, glyph_id, _, _ in trace.get("chars", ()):
                if not 0 < codepoint <= 0x10FFFF or not 0 <= glyph_id < len(glyph_order):
                    continue
                glyph_name = cmap.get(codepoint)
                if glyph_name is None:
                    continue
                checked += 1
                if glyph_order[glyph_id] != glyph_name:
                    return False
            return True if checked else None
    except (TTLibError, KeyError, UnicodeError, OSError, ValueError):
        return None


def _style_matches(span, font):
    flags = int(span.get("flags", 0))
    return bool(flags & 16) == bool(font.flags.get("bold")) and bool(flags & 2) == bool(
        font.flags.get("italic")
    )


def _candidate_width_error(span, font):
    text = span.get("text", "")
    try:
        size = float(span.get("size", 0))
        width = float(span["bbox"][2]) - float(span["bbox"][0])
    except (KeyError, TypeError, ValueError):
        return None
    if not text or not size or not _covers(font, text):
        return None
    return abs(font.text_length(text, fontsize=size) - width)


def _select_embedded_candidate(candidates, span, traces):
    """Resolve same-named embedded resources from the selected run's evidence."""
    trace = _trace_for_span(traces, span)
    ranked = []
    for digest, candidate in candidates.items():
        buffer, font, _, _ = candidate
        glyph_match = _trace_glyph_match(buffer, trace)
        if glyph_match is False or not _style_matches(span, font):
            continue
        width_error = _candidate_width_error(span, font)
        if width_error is None:
            continue
        ranked.append((glyph_match is True, width_error, digest, candidate))
    if not ranked:
        return candidates

    traced = [item for item in ranked if item[0]]
    pool = traced or ranked
    pool.sort(key=lambda item: item[1])
    tolerance = max(0.5, float(span.get("size", 0)) * 0.05)
    if pool[0][1] > tolerance:
        return candidates
    if len(pool) > 1 and abs(pool[1][1] - pool[0][1]) <= 0.05:
        return candidates
    return {pool[0][2]: pool[0][3]}


class OriginalFonts:
    """Capture resources before redaction and reuse them throughout one page edit."""

    def __init__(self, page, allow_metric_fallback=False):
        self.page = page
        self.traces = page.get_texttrace()
        self.resources = page.get_fonts(full=True)
        self.allow_metric_fallback = allow_metric_fallback
        self.loaded = {}
        self.chosen = {}
        self.metrics = {}
        self.warnings: list[str] = []

    def _insert_external(self, buffer, font):
        fontname = "VellaInstalled" + hashlib.sha256(buffer).hexdigest()[:16]
        self.page.insert_font(fontname=fontname, fontbuffer=buffer)
        return fontname, font

    def _fallback(self, key, name, text):
        if not self.allow_metric_fallback:
            return None
        alias = _compatible_alias(key)
        if not alias:
            return None
        match = _external_font(alias, text)
        if not match:
            return None
        buffer, font, path = match
        resolved = self._insert_external(buffer, font)
        warning = (
            f"Used metric-compatible {Path(path).stem} for {name}; "
            "the exact original face was unavailable."
        )
        if warning not in self.warnings:
            self.warnings.append(warning)
        return resolved

    def resolve(self, span, text):
        name = span.get("font", "")
        key = _name(name)
        candidates = {}
        for resource in self.resources:
            xref, _, _, basename, _, _, _ = resource
            if xref not in self.loaded:
                try:
                    _, _, _, buffer = self.page.parent.extract_font(xref)
                    font = fitz.Font(fontbuffer=buffer) if buffer else None
                except (RuntimeError, ValueError):
                    buffer, font = b"", None
                self.loaded[xref] = (buffer, font, _font_aliases(buffer, basename, font))
            buffer, font, aliases = self.loaded[xref]
            if key in aliases and font is not None:
                candidates[hashlib.sha256(buffer).hexdigest()] = (buffer, font, aliases, xref)
        multiple_candidates = len(candidates) > 1
        if multiple_candidates:
            candidates = _select_embedded_candidate(candidates, span, self.traces)
        if len(candidates) > 1:
            raise OriginalFontError(
                f"More than one embedded font matches {name}, and the selected run "
                "does not distinguish them."
            )
        if not multiple_candidates and key in self.chosen:
            fontname, font = self.chosen[key]
            if _covers(font, text):
                return fontname, font

        resolved = None
        embedded_failure = False
        if candidates:
            buffer, font, aliases, xref = next(iter(candidates.values()))
            if not _covers(font, text):
                original_buffer = buffer
                try:
                    buffer = _restore_cmap(original_buffer, self.traces, aliases)
                    font = fitz.Font(fontbuffer=buffer)
                    if not _covers(font, text):
                        traces = list(self.traces)
                        for other in self.page.parent:
                            if other.number == self.page.number:
                                continue
                            matches = {
                                r[0] for r in other.get_fonts(full=True) if _name(r[3]) in aliases
                            }
                            if matches and all(
                                ref == xref or other.parent.extract_font(ref)[3] == original_buffer
                                for ref in matches
                            ):
                                traces.extend(other.get_texttrace())
                        buffer = _restore_cmap(original_buffer, traces, aliases)
                        font = fitz.Font(fontbuffer=buffer)
                except (TTLibError, RuntimeError, KeyError, ValueError, OriginalFontError):
                    embedded_failure = True
            if _covers(font, text):
                fontname = "VellaOriginal" + hashlib.sha256(buffer).hexdigest()[:16]
                self.page.insert_font(fontname=fontname, fontbuffer=buffer)
                resolved = (fontname, font)

        if resolved is None:
            exact = _external_font(key, text)
            if exact:
                resolved = self._insert_external(exact[0], exact[1])

        if resolved is None and not candidates:
            builtin = next(
                (
                    alias
                    for alias, canonical in fitz.Base14_fontdict.items()
                    if _name(canonical) == key
                ),
                None,
            )
            if builtin:
                font = fitz.Font(builtin)
                if _covers(font, text):
                    resolved = (builtin, font)

        if resolved is None:
            resolved = self._fallback(key, name, text)

        if resolved is None:
            if candidates or embedded_failure:
                raise OriginalFontError(
                    f"The original font {name} does not contain all replacement characters, "
                    "and no exact installed face covers them. Install that font in PDF_FONT_DIRS, "
                    "allow a metric-compatible font, or turn off Preserve Style."
                )
            raise OriginalFontError(
                f"The original font {name} is not embedded and no exact installed face was found. "
                "Install it in PDF_FONT_DIRS, allow a metric-compatible font, or turn off Preserve Style."
            )

        fontname, font = resolved
        if not multiple_candidates:
            self.chosen[key] = (fontname, font)
        self.metrics[fontname] = font
        return fontname, font
