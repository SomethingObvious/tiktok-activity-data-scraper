"""Turn the count tables and analytics into one self-contained HTML page.

Reads the tables from post_data_collection.py (plus analytics_summary.json when
present) and writes processed_data/activity_report.html. The page loads nothing
from the internet, works with JavaScript disabled, and includes interactive
search, expandable tables, inline SVG charts, and dark/light mode.

    python post_processing/report.py
    python post_processing/report.py --open
    python post_processing/report.py --top-n 25 --include-export
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import math
import os
import re
import sys
import time
import urllib.parse
import webbrowser
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loguru import logger as log

DEFAULT_COUNTS_DIR = Path("scraper_data/post_processing/json_output_directory")
DEFAULT_OUTPUT = Path("processed_data") / "activity_report.html"
TOP_N = 15
MAX_EMBEDDED_ROWS = 500
_SAFE_HANDLE_RE = re.compile(r"^[A-Za-z0-9._]{1,64}$")
_SAFE_POST_URL_RE = re.compile(r"^https://www\.tiktok\.com/@[A-Za-z0-9._]{1,64}/(?:video|photo)/\d+$")
_DIGITS_RE = re.compile(r"^\d+$")

COUNTRY_NAMES: dict[str, str] = {
    "AE": "United Arab Emirates",
    "AR": "Argentina",
    "AT": "Austria",
    "AU": "Australia",
    "BD": "Bangladesh",
    "BE": "Belgium",
    "BG": "Bulgaria",
    "BO": "Bolivia",
    "BR": "Brazil",
    "CA": "Canada",
    "CH": "Switzerland",
    "CL": "Chile",
    "CN": "China",
    "CO": "Colombia",
    "CR": "Costa Rica",
    "CZ": "Czechia",
    "DE": "Germany",
    "DK": "Denmark",
    "DO": "Dominican Republic",
    "DZ": "Algeria",
    "EC": "Ecuador",
    "EG": "Egypt",
    "ES": "Spain",
    "FI": "Finland",
    "FR": "France",
    "GB": "United Kingdom",
    "GH": "Ghana",
    "GR": "Greece",
    "GT": "Guatemala",
    "HK": "Hong Kong",
    "HR": "Croatia",
    "HU": "Hungary",
    "ID": "Indonesia",
    "IE": "Ireland",
    "IL": "Israel",
    "IN": "India",
    "IQ": "Iraq",
    "IT": "Italy",
    "JM": "Jamaica",
    "JO": "Jordan",
    "JP": "Japan",
    "KE": "Kenya",
    "KH": "Cambodia",
    "KR": "South Korea",
    "KW": "Kuwait",
    "KZ": "Kazakhstan",
    "LB": "Lebanon",
    "LK": "Sri Lanka",
    "MA": "Morocco",
    "MM": "Myanmar",
    "MX": "Mexico",
    "MY": "Malaysia",
    "NG": "Nigeria",
    "NL": "Netherlands",
    "NO": "Norway",
    "NP": "Nepal",
    "NZ": "New Zealand",
    "PA": "Panama",
    "PE": "Peru",
    "PH": "Philippines",
    "PK": "Pakistan",
    "PL": "Poland",
    "PR": "Puerto Rico",
    "PT": "Portugal",
    "QA": "Qatar",
    "RO": "Romania",
    "RS": "Serbia",
    "RU": "Russia",
    "SA": "Saudi Arabia",
    "SE": "Sweden",
    "SG": "Singapore",
    "SK": "Slovakia",
    "TH": "Thailand",
    "TN": "Tunisia",
    "TR": "Turkey",
    "TW": "Taiwan",
    "UA": "Ukraine",
    "US": "United States",
    "UY": "Uruguay",
    "UZ": "Uzbekistan",
    "VE": "Venezuela",
    "VN": "Vietnam",
    "ZA": "South Africa",
}

LANGUAGE_NAMES: dict[str, str] = {
    "ar": "Arabic",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "ca": "Catalan",
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fa": "Persian",
    "fi": "Finnish",
    "fil": "Filipino",
    "fr": "French",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "kk": "Kazakh",
    "km": "Khmer",
    "ko": "Korean",
    "ms": "Malay",
    "nb": "Norwegian",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sk": "Slovak",
    "sr": "Serbian",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "th": "Thai",
    "tl": "Tagalog",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "vi": "Vietnamese",
    "zh": "Chinese",
}

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# High-contrast accessible palette on both light and dark surfaces.
SERIES_COLORS = (
    "#d91b42",
    "#0d9488",
    "#d97706",
    "#7c3aed",
    "#059669",
    "#2563eb",
    "#db2777",
    "#64748b",
)


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _as_int(value: Any, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
        return int(num) if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _as_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _load(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8-sig") as file:
            return json.load(file)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        log.warning(f"Left {path.name} out of the report, as it isn't valid JSON ({exc})")
        return None


def _load_counts(path: Path) -> dict[str, int] | None:
    """Load a count table dict safely, rejecting non-dict JSON and non-numeric values."""
    data = _load(path)
    if data is None:
        return None
    if not isinstance(data, dict):
        log.warning(f"Left {path.name} out of the report, as it isn't a JSON object")
        return None
    cleaned: dict[str, int] = {}
    for key, value in data.items():
        if not key or isinstance(value, bool):
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            continue
        if num > 0:
            cleaned[str(key)] = num
    return cleaned


def _top_items(counts: dict[str, Any] | None, limit: int = TOP_N) -> list[tuple[str, int]]:
    """The biggest (name, count) pairs, largest first with deterministic tie-breaking."""
    if not counts or not isinstance(counts, Mapping):
        return []
    pairs: list[tuple[str, int]] = []
    for name, value in counts.items():
        if not name or isinstance(value, bool):
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            continue
        pairs.append((str(name), num))
    pairs.sort(key=lambda pair: (-pair[1], pair[0].casefold()))
    return pairs[:limit]


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safe to embed inside <script type='application/json'> without XSS breakout."""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_duration_human(seconds: int) -> str:
    if seconds <= 0:
        return "0m"
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"{days}d {rem_h}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{max(1, minutes)}m"


def _format_compact(num: Any) -> str:
    n = _as_int(num)
    if n is None:
        return "-"
    if n >= 999_950_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 999_950:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return f"{n:,}"


def _format_location(code: str) -> str:
    upper = code.strip().upper()
    name = COUNTRY_NAMES.get(upper)
    return f"{name} ({upper})" if name else code


def _format_language(code: str) -> str:
    low = code.strip().lower()
    base = low.split("-", 1)[0].split("_", 1)[0]
    name = LANGUAGE_NAMES.get(low) or LANGUAGE_NAMES.get(base)
    return f"{name} ({low})" if name else code


def _creator_link_html(handle: str) -> str:
    escaped = html.escape(handle)
    if handle != "Unknown" and _SAFE_HANDLE_RE.fullmatch(handle):
        href = f"https://www.tiktok.com/@{urllib.parse.quote(handle, safe='._')}"
        return (
            f'<a class="creator-link" href="{href}" target="_blank" '
            f'rel="noopener noreferrer">@{escaped}</a>'
        )
    return escaped


def _bars(
    items: list[tuple[str, int]],
    total: int | None = None,
    *,
    link_creators: bool = False,
    table_id: str | None = None,
) -> str:
    """Bar rows scaled to the largest count, with a share of total when it's given."""
    if not items:
        return '<p class="empty">There\'s nothing to show here yet.</p>'
    top = max((max(0, value) for _, value in items), default=1) or 1
    rows = []
    for name, value in items:
        width = max(0.0, min(100.0, value / top * 100))
        share = f" · {value / total * 100:.1f}%" if total and total > 0 else ""
        label_html = _creator_link_html(name) if link_creators else html.escape(name)
        rows.append(
            '<div class="row">'
            f'<span class="label" title="{html.escape(name)}">{label_html}</span>'
            '<span class="track"><span class="fill" style="width:'
            f'{width:.1f}%"></span></span>'
            f'<span class="count">{value:,}{share}</span>'
            "</div>"
        )
    attr = f' data-table="{html.escape(table_id)}"' if table_id else ""
    return f'<div class="bars"{attr}>' + "\n".join(rows) + "</div>"


def _interactive_table_controls(
    table_id: str, total_rows: int, embedded_count: int, visible: int
) -> str:
    if total_rows <= 0:
        return ""
    tid = html.escape(table_id)
    if total_rows <= visible:
        return (
            f'<div class="table-controls table-controls-compact" data-controls="{tid}">'
            f'<button type="button" class="btn" data-csv="{tid}">CSV</button>'
            "</div>"
        )
    extra = f" (top {embedded_count:,} searchable)" if total_rows > embedded_count else ""
    mid_btn = (
        f'<button type="button" class="btn" data-limit="{tid}" data-n="50" '
        'aria-pressed="false">Top 50</button>'
        if visible < 50 < embedded_count
        else ""
    )
    all_label = "All" if total_rows <= embedded_count else f"Top {embedded_count:,}"
    return (
        f'<div class="table-controls" data-controls="{tid}">'
        f'<input class="search" type="search" placeholder="Filter..." aria-label="Filter {tid}" '
        f'data-search="{tid}">'
        f'<span class="row-meta" aria-live="polite" data-meta="{tid}">'
        f"Showing {visible} of {total_rows:,}{extra}</span>"
        '<div class="btn-group">'
        f'<button type="button" class="btn" data-limit="{tid}" data-n="{visible}" '
        f'aria-pressed="true">Top {visible}</button>'
        f"{mid_btn}"
        f'<button type="button" class="btn" data-limit="{tid}" data-n="{embedded_count}" '
        f'aria-pressed="false">{all_label}</button>'
        f'<button type="button" class="btn" data-csv="{tid}">CSV</button>'
        "</div></div>"
    )


def _section(
    title: str,
    subtitle: str,
    body: str,
    *,
    section_id: str | None = None,
    footnote: str | None = None,
) -> str:
    sid = f' id="{html.escape(section_id)}"' if section_id else ""
    foot = f'<p class="footnote">{html.escape(footnote)}</p>' if footnote else ""
    return (
        f'<section class="card"{sid}><h2>{html.escape(title)}</h2>'
        f'<p class="sub">{html.escape(subtitle)}</p>{body}{foot}</section>'
    )


def _stat(value: str, label: str) -> str:
    return (
        f'<div class="stat"><div class="num">{html.escape(value)}</div>'
        f'<div class="lbl">{html.escape(label)}</div></div>'
    )


def _label_indices(n: int, max_labels: int = 8) -> set[int]:
    """Pick evenly spaced x-axis indices without letting the final two labels overlap."""
    if n <= max_labels:
        return set(range(n))
    step = max(1, math.ceil(n / max_labels))
    chosen = set(range(0, n, step))
    last = n - 1
    if last not in chosen:
        # Drop the nearest previous tick if it's closer than half a step from the final tick.
        prev = max(chosen)
        if last - prev < max(2, step // 2):
            chosen.discard(prev)
        chosen.add(last)
    return chosen


def _svg_monthly_timeline(monthly: Any) -> str:
    if not isinstance(monthly, Mapping) or not monthly:
        return ""
    items: list[tuple[str, int]] = []
    for k, v in monthly.items():
        num = _as_int(v)
        if k and num is not None and num >= 0:
            items.append((str(k), num))
    if not items:
        return ""
    items.sort(key=lambda kv: kv[0])
    w, h = 760, 195
    pad_l, pad_r, pad_t, pad_b = 46, 16, 18, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    max_val = max((v for _, v in items), default=0) or 1
    mid_val = max_val // 2
    n = len(items)
    step = plot_w / max(n, 1)
    bar_w = max(2.0, min(28.0, step * 0.72))
    ticks = _label_indices(n, 8)

    rects: list[str] = []
    labels: list[str] = []
    for idx, (month, count) in enumerate(items):
        bar_h = count / max_val * plot_h
        x = pad_l + idx * step + (step - bar_w) / 2
        y = pad_t + plot_h - bar_h
        rects.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{max(0.5, bar_h):.1f}" '
            f'rx="2" class="svg-bar"><title>{html.escape(month)}: {count:,}</title></rect>'
        )
        if idx in ticks:
            lx = x + bar_w / 2
            labels.append(
                f'<text x="{lx:.1f}" y="{h - 10}" text-anchor="middle" class="svg-lbl">'
                f"{html.escape(month)}</text>"
            )

    peak_m, peak_v = max(items, key=lambda kv: kv[1])
    mid_y = pad_t + plot_h / 2
    grid = (
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{w - pad_r}" y2="{pad_t}" class="svg-grid"/>'
        f'<line x1="{pad_l}" y1="{mid_y:.1f}" x2="{w - pad_r}" y2="{mid_y:.1f}" '
        'class="svg-grid svg-grid-mid"/>'
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{w - pad_r}" y2="{pad_t + plot_h}" '
        'class="svg-grid"/>'
        f'<text x="{pad_l - 6}" y="{pad_t + 4}" text-anchor="end" class="svg-lbl">'
        f"{max_val:,}</text>"
        f'<text x="{pad_l - 6}" y="{mid_y + 4:.1f}" text-anchor="end" class="svg-lbl">'
        f"{mid_val:,}</text>"
        f'<text x="{pad_l - 6}" y="{pad_t + plot_h + 4}" text-anchor="end" class="svg-lbl">0</text>'
    )
    return (
        '<div class="chart-wrap">'
        f'<svg viewBox="0 0 {w} {h}" aria-label="Monthly activity timeline">'
        f"<title>Monthly Activity Timeline (peak {html.escape(peak_m)}: {peak_v:,})</title>"
        f"{grid}{''.join(rects)}{''.join(labels)}</svg>"
        f'<p class="footnote">Peak month: {html.escape(peak_m)} ({peak_v:,} posts).</p></div>'
    )


def _svg_heatmap(grid_7x24: Any, tz_name: str) -> str:
    if not isinstance(grid_7x24, list) or len(grid_7x24) != 7:
        return ""
    clean_grid: list[list[int]] = []
    for row in grid_7x24:
        if not isinstance(row, list):
            return ""
        clean_grid.append(
            [max(0, _as_int(row[hr], 0) or 0) if hr < len(row) else 0 for hr in range(24)]
        )
    max_val = max((cell for row in clean_grid for cell in row), default=0)
    if max_val <= 0:
        return ""
    cell_w, cell_h, gap = 26, 20, 3
    pad_l, pad_t = 42, 22
    w = pad_l + 24 * (cell_w + gap) + 8
    h = pad_t + 7 * (cell_h + gap) + 12

    elems: list[str] = []
    for hr in range(0, 24, 3):
        x = pad_l + hr * (cell_w + gap) + cell_w / 2
        elems.append(
            f'<text x="{x:.1f}" y="14" text-anchor="middle" class="svg-lbl">{hr:02d}</text>'
        )
    peak_day, peak_hr, peak_val = 0, 0, -1
    for d in range(7):
        y = pad_t + d * (cell_h + gap)
        elems.append(
            f'<text x="{pad_l - 6}" y="{y + cell_h * 0.72:.1f}" text-anchor="end" class="svg-lbl">'
            f"{WEEKDAYS[d]}</text>"
        )
        for hr in range(24):
            val = clean_grid[d][hr]
            if val > peak_val:
                peak_day, peak_hr, peak_val = d, hr, val
            # Square-root scale keeps moderate hours legible alongside a single spike hour.
            alpha = 0.08 if val == 0 else (0.18 + 0.82 * math.sqrt(val / max_val))
            x = pad_l + hr * (cell_w + gap)
            elems.append(
                f'<rect x="{x}" y="{y}" width="{cell_w}" height="{cell_h}" rx="3" '
                f'fill="var(--accent)" fill-opacity="{alpha:.2f}">'
                f"<title>{WEEKDAYS[d]} {hr:02d}:00 ({html.escape(tz_name)}): {val:,}</title></rect>"
            )
    return (
        '<div class="chart-wrap">'
        f'<svg viewBox="0 0 {w} {h}" aria-label="Weekday by hour activity heatmap">'
        f"<title>Activity Heatmap ({html.escape(tz_name)})</title>"
        f"{''.join(elems)}</svg>"
        f'<p class="footnote">Most active hour: {WEEKDAYS[peak_day]} around {peak_hr:02d}:00 '
        f"({peak_val:,} likes, timezone: {html.escape(tz_name)}).</p></div>"
    )


def _svg_topic_evolution(evol: Any) -> str:
    if not isinstance(evol, Mapping):
        return ""
    months = _as_list(evol.get("months"))
    raw_series = _as_dict(evol.get("series"))
    if len(months) < 2 or not raw_series:
        return ""
    series: dict[str, list[int]] = {}
    for k, vals in raw_series.items():
        if isinstance(vals, list):
            series[str(k)] = [max(0, _as_int(v, 0) or 0) for v in vals]
    if not series:
        return ""
    topic_names = list(series.keys())[:6]
    totals_per_month = [
        sum(series[t][i] for t in topic_names if i < len(series[t]))
        for i in range(len(months))
    ]
    max_total = max(totals_per_month, default=0)
    if max_total <= 0:
        return ""

    w, h = 760, 200
    pad_l, pad_r, pad_t, pad_b = 46, 16, 16, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    n = len(months)
    step = plot_w / n
    bar_w = max(3.0, min(30.0, step * 0.72))
    ticks = _label_indices(n, 8)

    elems: list[str] = [
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{w - pad_r}" y2="{pad_t}" class="svg-grid"/>',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{w - pad_r}" y2="{pad_t + plot_h}" '
        'class="svg-grid"/>',
        f'<text x="{pad_l - 6}" y="{pad_t + 4}" text-anchor="end" class="svg-lbl">'
        f"{max_total:,}</text>",
        f'<text x="{pad_l - 6}" y="{pad_t + plot_h + 4}" text-anchor="end" '
        'class="svg-lbl">0</text>',
    ]
    for i, month in enumerate(months):
        x = pad_l + i * step + (step - bar_w) / 2
        y_cursor = float(pad_t + plot_h)
        for s_idx, topic in enumerate(topic_names):
            val = series[topic][i] if i < len(series[topic]) else 0
            if val <= 0:
                continue
            seg_h = val / max_total * plot_h
            y_cursor -= seg_h
            color = SERIES_COLORS[s_idx % len(SERIES_COLORS)]
            elems.append(
                f'<rect x="{x:.1f}" y="{y_cursor:.1f}" width="{bar_w:.1f}" height="{seg_h:.1f}" '
                f'fill="{color}"><title>{html.escape(str(month))} · {html.escape(topic)}: {val:,}'
                "</title></rect>"
            )
        if i in ticks:
            elems.append(
                f'<text x="{x + bar_w / 2:.1f}" y="{h - 10}" text-anchor="middle" '
                f'class="svg-lbl">{html.escape(str(month))}</text>'
            )

    legend = "".join(
        f'<span class="legend-item"><span class="swatch" style="background:'
        f'{SERIES_COLORS[i % len(SERIES_COLORS)]}"></span>{html.escape(t)}</span>'
        for i, t in enumerate(topic_names)
    )
    return (
        '<div class="chart-wrap">'
        f'<div class="legend">{legend}</div>'
        f'<svg viewBox="0 0 {w} {h}" aria-label="Topic evolution over time">'
        f"<title>Top Topics Over Time</title>{''.join(elems)}</svg></div>"
    )


def _highlights_html(highlights: Any) -> str:
    if not isinstance(highlights, Mapping):
        return ""
    specs = (
        ("mostViral", "Most Viral", lambda h: f"{_format_compact(h.get('plays'))} plays"),
        ("mostSaved", "Most Saved", lambda h: f"{_format_compact(h.get('saves'))} saves"),
        (
            "mostCommented",
            "Most Commented",
            lambda h: f"{_format_compact(h.get('comments'))} comments",
        ),
        (
            "highestSaveRate",
            "Highest Save-to-Like",
            lambda h: f"{(_as_float(h.get('saveToLikeRatio'), 0.0) or 0.0) * 100:.1f}% save/like",
        ),
        ("hiddenGem", "Hidden Gem", lambda h: f"{_format_compact(h.get('plays'))} plays"),
        ("longest", "Longest Video", lambda h: f"{_as_int(h.get('duration'), 0) or 0}s"),
        ("oldest", "Oldest Video Liked", lambda h: f"posted {h.get('createTime', '')}"),
    )
    cards: list[str] = []
    for key, label, metric_fn in specs:
        item = highlights.get(key)
        if not isinstance(item, Mapping):
            continue
        pid = str(item.get("id") or "")
        author = str(item.get("author") or "Unknown")
        desc = str(item.get("desc") or "").strip() or "(no caption)"
        metric = metric_fn(item)
        raw_url = str(item.get("url") or "").strip()
        url = ""
        if _SAFE_POST_URL_RE.fullmatch(raw_url):
            url = raw_url
        elif _DIGITS_RE.fullmatch(pid):
            safe_author = (
                urllib.parse.quote(author, safe="._")
                if author != "Unknown" and _SAFE_HANDLE_RE.fullmatch(author)
                else "i"
            )
            url = f"https://www.tiktok.com/@{safe_author}/video/{pid}"
        link = (
            f'<a class="hl-link" href="{url}" target="_blank" rel="noopener noreferrer">'
            "Open on TikTok</a>"
            if url
            else ""
        )
        cards.append(
            '<article class="hl-card">'
            f'<div class="hl-tag">{html.escape(label)}</div>'
            f'<div class="hl-metric">{html.escape(metric)}</div>'
            f'<div class="hl-author">@{html.escape(author)}</div>'
            f'<p class="hl-desc">{html.escape(desc)}</p>'
            f"{link}</article>"
        )
    return f'<div class="hl-grid">{"".join(cards)}</div>' if cards else ""


def _creators_detail_table(rows: Any, limit: int) -> str:
    if not isinstance(rows, list):
        return ""
    valid = [r for r in rows if isinstance(r, Mapping) and r.get("uniqueId")][:limit]
    if not valid:
        return ""
    body_rows: list[str] = []
    for row in valid:
        handle = str(row["uniqueId"])
        likes = _as_int(row.get("likedPosts"), 0) or 0
        med = _format_compact(row.get("medianPlays"))
        topics = ", ".join(str(row.get("topTopics") or "").split("|")[:3]) or "-"
        first = str(row.get("firstLikedAt") or "")[:10]
        last = str(row.get("lastLikedAt") or "")[:10]
        span = f"{first} to {last}" if first and last and first != last else (first or "-")
        followed = row.get("isFollowed")
        badge = ""
        if followed is True:
            badge = ' <span class="badge">Following</span>'
        elif followed is False:
            badge = ' <span class="badge badge-muted">FYP</span>'
        body_rows.append(
            "<tr>"
            f"<td>{_creator_link_html(handle)}{badge}</td>"
            f'<td class="num-cell">{likes:,}</td>'
            f'<td class="num-cell">{html.escape(med)}</td>'
            f"<td>{html.escape(topics)}</td>"
            f'<td class="muted-cell">{html.escape(span)}</td>'
            "</tr>"
        )
    return (
        '<div class="table-scroll"><table class="data-table">'
        "<thead><tr><th>Creator</th><th class='num-cell'>Likes</th>"
        "<th class='num-cell'>Median Plays</th><th>Top Topics</th><th>Date Span</th></tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table></div>"
    )


def _coverage_banner(cov: Any) -> str:
    if not isinstance(cov, Mapping):
        return ""
    pct = _as_float(cov.get("tagCoveragePct"))
    if pct is None:
        return ""
    unlabelled_n = _as_int(cov.get("uniqueUnlabelledTags"), 0) or 0
    top_un = _as_list(cov.get("topUnlabelledTags"))
    chips = " ".join(
        f'<span class="chip">#{html.escape(str(item.get("tag", "")))} '
        f"({_as_int(item.get('count'), 0) or 0})</span>"
        for item in top_un[:6]
        if isinstance(item, Mapping) and item.get("tag")
    )
    recovered = sum(
        _as_int(cov.get(k), 0) or 0 for k in ("byDiversification", "byEntity", "byCaption", "byLlm")
    )
    extra = (
        f" Multi-signal classification also recovered {recovered:,} "
        "zero-hashtag or filler-only posts."
        if recovered > 0
        else ""
    )
    hint = (
        " Run <code>python pipeline.py --skip-scrape --label</code> or edit "
        "<code>my_topics.csv</code>."
        if unlabelled_n > 0
        else ""
    )
    return (
        '<div class="coverage">'
        f'<div class="cov-head"><strong>Hashtag Topic Coverage: {pct:.1f}%</strong>'
        f'<span>{unlabelled_n:,} unknown tag(s) remaining</span></div>'
        '<div class="track"><span class="fill" style="width:'
        f'{max(0.0, min(100.0, pct)):.1f}%"></span></div>'
        f'<p class="cov-note">{html.escape(extra.strip())}{hint}</p>'
        + (f'<div class="chips">{chips}</div>' if chips else "")
        + "</div>"
    )


def _build_export_sections(
    export_data: Mapping[str, Any], top_n: int, embedded_tables: dict[str, Any]
) -> tuple[list[str], list[tuple[str, str]]]:
    sections: list[str] = []
    nav_links: list[tuple[str, str]] = []
    counts = _as_dict(export_data.get("counts"))
    social = _as_dict(export_data.get("social"))
    pills = []
    for key, label in (
        ("watches", "videos watched"),
        ("searches", "searches"),
        ("comments", "comments posted"),
        ("shares", "shares"),
        ("reposts", "reposts"),
        ("favoriteSounds", "saved sounds"),
        ("favoriteHashtags", "saved hashtags"),
        ("favoriteEffects", "saved effects"),
    ):
        val = _as_int(counts.get(key), 0) or 0
        if val > 0:
            pills.append(_stat(f"{val:,}", label))
    for skey, slabel in (
        ("following", "following"),
        ("followers", "followers"),
        ("mutuals", "mutuals"),
    ):
        sval = _as_int(social.get(skey), 0) or 0
        if sval > 0:
            pills.append(_stat(f"{sval:,}", slabel))
    followed_pct = _as_float(social.get("followedLikeSharePct"))
    if followed_pct is not None:
        pills.append(_stat(f"{followed_pct:g}%", "likes from followed accounts"))
    avg_comment_len = _as_float(export_data.get("avgCommentLength"))
    if avg_comment_len and avg_comment_len > 0:
        pills.append(_stat(f"{avg_comment_len:.0f} chars", "avg comment length"))

    watch_timeline = _svg_monthly_timeline(export_data.get("watchByMonth"))
    if pills or watch_timeline:
        nav_links.append(("export-overview", "Account Export"))
        sections.append(
            _section(
                "Account Export Overview",
                "Zero-scrape activity directly from your TikTok export (private personal history).",
                (f'<div class="stats">{"".join(pills)}</div>' if pills else "") + watch_timeline,
                section_id="export-overview",
            )
        )

    top_searches: list[tuple[str, int]] = []
    for item in _as_list(export_data.get("topSearches")):
        if isinstance(item, Mapping) and item.get("query"):
            cnt = _as_int(item.get("count"), 0) or 0
            if cnt > 0:
                top_searches.append((str(item["query"]), cnt))
    if top_searches:
        embedded = top_searches[:MAX_EMBEDDED_ROWS]
        visible = min(top_n, len(embedded))
        embedded_tables["searches"] = {
            "rows": embedded,
            "total": None,
            "totalRows": len(top_searches),
            "defaultLimit": visible,
            "linkCreators": False,
        }
        controls = _interactive_table_controls(
            "searches", len(top_searches), len(embedded), visible
        )
        nav_links.append(("searches", "Searches"))
        sections.append(
            _section(
                "Top Search Queries",
                "Terms you searched for most often in TikTok.",
                controls + _bars(embedded[:visible], table_id="searches"),
                section_id="searches",
            )
        )

    search_topics = _top_items(export_data.get("searchTopics"), limit=top_n)
    if search_topics:
        nav_links.append(("search-topics", "Search Topics"))
        sections.append(
            _section(
                "Topics You Searched For",
                "Canonical topics matched across your TikTok search queries.",
                _bars(search_topics),
                section_id="search-topics",
            )
        )

    unfollowed: list[tuple[str, int]] = []
    for item in _as_list(social.get("topUnfollowedLikedCreators")):
        if isinstance(item, Mapping) and item.get("creator"):
            cnt = _as_int(item.get("likes"), 0) or 0
            if cnt > 0:
                unfollowed.append((str(item["creator"]), cnt))
    if unfollowed:
        nav_links.append(("unfollowed", "Unfollowed Favorites"))
        sections.append(
            _section(
                "Most-Liked Accounts You Do Not Follow",
                "Creators you repeatedly liked from your For You feed without following.",
                _bars(unfollowed[:top_n], link_creators=True),
                section_id="unfollowed",
            )
        )

    share_methods = _top_items(export_data.get("shareMethods"), limit=top_n)
    if share_methods:
        nav_links.append(("shares", "Shares"))
        sections.append(
            _section(
                "Share Methods",
                "How you shared TikTok posts externally or in-app.",
                _bars(share_methods),
                section_id="shares",
            )
        )

    return sections, nav_links


def build_html(
    counts_dir: Path,
    *,
    top_n: int = TOP_N,
    analytics_path: Path | None = None,
    include_export: bool = False,
) -> str | None:
    """Build the page from whatever step outputs exist, or None if there are none yet."""
    resolved_analytics = analytics_path or (counts_dir.parent / "analytics_summary.json")
    raw_analytics = _load(resolved_analytics)
    analytics: dict[str, Any] = raw_analytics if isinstance(raw_analytics, dict) else {}
    raw_overview = analytics.get("overview")
    overview: dict[str, Any] = raw_overview if isinstance(raw_overview, dict) else {}
    raw_export = analytics.get("exportActivity")
    export_data: dict[str, Any] | None = raw_export if isinstance(raw_export, dict) else None

    # When tally ran --export-only after an earlier scrape, analytics_summary.json has
    # totalPosts == 0 with exportActivity; ignore stale scraped JSON count tables.
    overview_total = _as_int(overview.get("totalPosts"))
    is_export_only_summary = (
        export_data is not None and "totalPosts" in overview and overview_total == 0
    )

    if is_export_only_summary:
        creators = locations = labels = hashtags = topics = details = None
        suggested = sounds = languages = duration_buckets = follower_tiers = None
        mentions = pois = effects = topics_ext = None
        verified: dict[str, int] = {}
    else:
        creators = _load_counts(counts_dir / "uniqueId.json")
        locations = _load_counts(counts_dir / "locationCreated.json")
        verified_raw = _load(counts_dir / "verified.json")
        verified = {}
        if isinstance(verified_raw, dict):
            for k, v in verified_raw.items():
                val = _as_int(v)
                if val is not None and val >= 0:
                    verified[str(k).lower()] = val

        labels = _load_counts(counts_dir / "diversificationLabels.json")
        hashtags = _load_counts(counts_dir / "hashtagName.json")
        topics = _load_counts(counts_dir / "topic.json")
        if topics:
            topics.pop("People and Personal Accounts", None)
        topics_ext = _load_counts(counts_dir / "topicExtended.json")
        if topics_ext:
            topics_ext.pop("People and Personal Accounts", None)
        details = _load_counts(counts_dir / "detail.json")
        suggested = _load_counts(counts_dir / "suggestedWords.json")
        sounds = _load_counts(counts_dir / "sound.json")
        languages = _load_counts(counts_dir / "language.json")
        duration_buckets = _load_counts(counts_dir / "durationBucket.json")
        follower_tiers = _load_counts(counts_dir / "followerTier.json")
        mentions = _load_counts(counts_dir / "mentions.json")
        pois = _load_counts(counts_dir / "poi.json")
        effects = _load_counts(counts_dir / "effects.json")

    has_scraped = any(
        [
            creators,
            locations,
            labels,
            hashtags,
            topics,
            topics_ext,
            details,
            suggested,
            sounds,
            languages,
            duration_buckets,
            follower_tiers,
            mentions,
            pois,
            effects,
        ]
    )
    if not has_scraped and not export_data:
        return None

    verified_true = verified.get("true", 0)
    verified_false = verified.get("false", 0)
    total_posts = verified_true + verified_false or sum((creators or {}).values())
    if not total_posts and overview_total and overview_total > 0:
        total_posts = overview_total

    known_creators = {k: v for k, v in (creators or {}).items() if k != "Unknown"}
    unknown_creator_posts = (creators or {}).get("Unknown", 0)
    known_locations = {k: v for k, v in (locations or {}).items() if k != "Unknown"}
    unknown_location_posts = (locations or {}).get("Unknown", 0)
    top_location = _top_items(known_locations, 1)

    stats: list[str] = []
    if total_posts > 0:
        stats.append(_stat(f"{total_posts:,}", "posts analyzed"))
    if known_creators:
        stats.append(_stat(f"{len(known_creators):,}", "different creators"))
    if verified_true + verified_false > 0:
        verified_pct = verified_true / (verified_true + verified_false) * 100
        stats.append(_stat(f"{verified_pct:.0f}%", "from verified accounts"))
    if top_location:
        stats.append(_stat(top_location[0][0], "top location"))

    total_dur = _as_int(overview.get("totalDurationSeconds"))
    if total_dur and total_dur > 0:
        stats.append(_stat(_format_duration_human(total_dur), "total video runtime"))
    med_plays = _as_int(overview.get("medianPlays"))
    if med_plays and med_plays > 0:
        stats.append(_stat(_format_compact(med_plays), "median video views"))
    fav_pct = _as_float(overview.get("favoritePct"))
    if fav_pct and fav_pct > 0:
        stats.append(_stat(f"{fav_pct:g}%", "also bookmarked"))
    unavail_n = _as_int(overview.get("unavailableCount"))
    if unavail_n and unavail_n > 0:
        rot_pct = _as_float(overview.get("linkRotPct"), 0.0) or 0.0
        stats.append(_stat(f"{rot_pct:g}%", f"deleted / private ({unavail_n:,})"))

    nav_links: list[tuple[str, str]] = []
    sections: list[str] = []
    embedded_tables: dict[str, Any] = {}

    def add_ranked_section(
        table_id: str,
        title: str,
        subtitle: str,
        counts: Mapping[str, int] | None,
        *,
        total: int | None = None,
        link_creators: bool = False,
        formatter: Any = None,
        footnote: str | None = None,
    ) -> None:
        if not counts:
            return
        total_rows = len(counts)
        all_items = _top_items(dict(counts), limit=MAX_EMBEDDED_ROWS)
        if not all_items:
            return
        if formatter is not None:
            all_items = [(formatter(k), v) for k, v in all_items]
        visible = min(top_n, len(all_items))
        embedded_tables[table_id] = {
            "rows": all_items,
            "total": total,
            "totalRows": total_rows,
            "defaultLimit": visible,
            "linkCreators": link_creators,
        }
        body = _interactive_table_controls(table_id, total_rows, len(all_items), visible) + _bars(
            all_items[:visible], total, link_creators=link_creators, table_id=table_id
        )
        nav_links.append((table_id, title))
        sections.append(_section(title, subtitle, body, section_id=table_id, footnote=footnote))

    # Coverage banner (when analytics present and posts had hashtags)
    coverage_html = ""
    cov = analytics.get("classificationCoverage")
    if isinstance(cov, dict) and total_posts > 0:
        coverage_html = _coverage_banner(cov)

    # Temporal SVG charts
    temporal = _as_dict(analytics.get("temporal"))
    tz_label = str(analytics.get("timezone") or "UTC")
    timeline_svg = _svg_monthly_timeline(temporal.get("likesByMonth"))
    heatmap_svg = _svg_heatmap(temporal.get("activityHeatmap"), tz_label)
    evol_svg = _svg_topic_evolution(temporal.get("topicEvolution"))
    binge = _as_dict(temporal.get("bingeSessions"))
    age_lag = _as_dict(temporal.get("contentAgeLag"))
    age_buckets_raw = _as_dict(age_lag.get("buckets"))
    age_bucket_order = ("<1h", "1-24h", "1-7d", "7-30d", "1-12m", "1y+")
    age_bucket_items = [
        (k, v)
        for k in age_bucket_order
        if (v := _as_int(age_buckets_raw.get(k))) is not None and v > 0
    ]
    age_lag_html = (
        "<h3>How Fresh Were Videos When You Liked Them</h3>" + _bars(age_bucket_items)
        if age_bucket_items
        else ""
    )
    if timeline_svg or heatmap_svg or evol_svg or age_lag_html:
        nav_links.append(("habits", "Time & Habits"))
        binge_bits: list[str] = []
        streak = _as_int(binge.get("longestDailyStreak"))
        if streak and streak > 0:
            binge_bits.append(f"Longest daily streak: {streak} days")
        max_sess = _as_int(binge.get("maxLikesInSession"))
        if max_sess and max_sess > 0:
            binge_bits.append(f"Biggest session: {max_sess} likes")
        late_pct = _as_float(binge.get("lateNightPct"))
        if late_pct and late_pct > 0:
            binge_bits.append(f"Late-night (00:00-05:00): {late_pct:g}%")
        age_med = _as_float(age_lag.get("medianDays"))
        if age_med is not None:
            binge_bits.append(f"Median video age when liked: {age_med:g} days")
        sections.append(
            _section(
                "Time & Habits",
                f"When you liked posts and how your top topics shifted over time ({tz_label}).",
                timeline_svg + heatmap_svg + evol_svg + age_lag_html,
                section_id="habits",
                footnote=" · ".join(binge_bits) if binge_bits else None,
            )
        )

    # Core ranked sections (preserving exact heading text for compatibility)
    add_ranked_section(
        "topics",
        "Top Topics",
        "Hashtags grouped by what they're about, so #gymtok and #workout both count "
        "toward Fitness. A tag the topic table doesn't know shows up as itself.",
        topics,
        total=total_posts or None,
    )
    if topics_ext and topics_ext != topics:
        source_bits = []
        if isinstance(cov, dict):
            for key, lbl in (
                ("byHashtag", "hashtags"),
                ("byDiversification", "categories"),
                ("byEntity", "places"),
                ("byCaption", "captions"),
                ("byLlm", "model"),
            ):
                val = _as_int(cov.get(key))
                if val and val > 0:
                    source_bits.append(f"{val:,} from {lbl}")
        add_ranked_section(
            "topics-all",
            "Topics (All Signals)",
            "Includes posts with no informative hashtags, classified from TikTok categories, "
            "tagged places, caption phrases, or --label-posts.",
            topics_ext,
            total=total_posts or None,
            footnote=", ".join(source_bits) if source_bits else None,
        )
    add_ranked_section(
        "details",
        "Specific Interests",
        "The particular things inside those topics, like Golden Retriever under Dogs "
        "or Nicki Minaj under Hip Hop.",
        details,
        total=total_posts or None,
    )
    add_ranked_section(
        "creators",
        "Top Creators",
        "The accounts you liked the most.",
        known_creators or creators,
        link_creators=True,
        footnote=f"{unknown_creator_posts:,} post(s) had no creator handle recorded."
        if unknown_creator_posts
        else None,
    )
    creators_table_html = _creators_detail_table(analytics.get("topCreatorsTable") or [], top_n)
    if creators_table_html:
        nav_links.append(("creators-detail", "Creator Breakdown"))
        sections.append(
            _section(
                "Creator Breakdown",
                "Likes, median video plays, top topics, and date span for your top creators.",
                creators_table_html,
                section_id="creators-detail",
            )
        )
    add_ranked_section(
        "categories",
        "Content Categories",
        "TikTok's own labels for the posts you liked, as a share of all of them.",
        labels,
        total=total_posts or None,
    )

    # Post highlights deck
    raw_highlights = analytics.get("highlights")
    highlights: dict[str, Any] = raw_highlights if isinstance(raw_highlights, dict) else {}
    hl_html = _highlights_html(highlights)
    if hl_html:
        nav_links.append(("highlights", "Highlights"))
        sections.append(
            _section(
                "Post Highlights",
                "Notable posts from your likes based on plays, saves, comments, and duration.",
                hl_html,
                section_id="highlights",
            )
        )

    # Content profile (duration, follower tiers, audio, languages, flags)
    profile_parts: list[str] = []
    if duration_buckets:
        dur_order = ("<15s", "15-30s", "30-60s", "1-3m", "3-10m", "10m+", "Photo / Carousel")
        dur_items = [(k, duration_buckets[k]) for k in dur_order if duration_buckets.get(k)]
        if dur_items:
            profile_parts.append("<h3>Video Length</h3>" + _bars(dur_items, total_posts or None))
    if follower_tiers:
        tier_order = (
            "Nano (<10K)",
            "Micro (10K-100K)",
            "Mid (100K-1M)",
            "Macro (1M-10M)",
            "Mega (10M+)",
        )
        tier_items = [(k, follower_tiers[k]) for k in tier_order if follower_tiers.get(k)]
        if tier_items:
            profile_parts.append("<h3>Creator Size</h3>" + _bars(tier_items, total_posts or None))
    engagement = _as_dict(analytics.get("engagement"))
    play_buckets_raw = _as_dict(engagement.get("playBuckets"))
    play_order = ("<10K", "10K-100K", "100K-1M", "1M-10M", "10M+")
    play_items = [
        (k, v)
        for k in play_order
        if (v := _as_int(play_buckets_raw.get(k))) is not None and v > 0
    ]
    if play_items:
        profile_parts.append(
            "<h3>Video Reach (Views)</h3>" + _bars(play_items, total_posts or None)
        )
    audio = _as_dict(analytics.get("audio"))
    flag_chips: list[str] = []
    for label_prefix, raw_val in (
        ("Original audio", audio.get("originalSoundPct")),
        ("Photo carousels", overview.get("photoPct")),
        ("Sponsored ads", overview.get("adPct")),
        ("AI-labelled", overview.get("aigcPct")),
        ("Avg like rate", engagement.get("avgLikeRatePct")),
        ("Avg save rate", engagement.get("avgSaveRatePct")),
        ("Avg share rate", engagement.get("avgShareRatePct")),
        ("Avg comment rate", engagement.get("avgCommentRatePct")),
    ):
        num_val = _as_float(raw_val)
        if num_val and num_val > 0:
            flag_chips.append(f"{label_prefix}: {num_val:g}%")
    if flag_chips:
        profile_parts.append(
            '<div class="chips">'
            + "".join(f'<span class="chip">{html.escape(c)}</span>' for c in flag_chips)
            + "</div>"
        )
    if profile_parts:
        nav_links.append(("profile", "Content Profile"))
        sections.append(
            _section(
                "Content Profile",
                "Length, creator reach, audio mix, and content flags across your likes.",
                "".join(profile_parts),
                section_id="profile",
            )
        )

    add_ranked_section(
        "sounds", "Top Sounds", "Audio tracks and original sounds heard most.", sounds
    )
    add_ranked_section("hashtags", "Top Hashtags", "Hashtags as they were written.", hashtags)
    add_ranked_section(
        "suggested",
        "Suggested Search Terms",
        "Related search keywords TikTok attached to the posts you liked.",
        suggested,
    )
    add_ranked_section(
        "locations",
        "Locations",
        "Where the posts were made.",
        known_locations or locations,
        formatter=_format_location if known_locations else None,
        footnote=f"{unknown_location_posts:,} post(s) had no location recorded."
        if unknown_location_posts and known_locations
        else None,
    )
    add_ranked_section(
        "languages",
        "Languages",
        "Caption languages detected by TikTok.",
        languages,
        total=total_posts or None,
        formatter=_format_language,
    )
    add_ranked_section(
        "mentions",
        "Top Mentions",
        "Accounts tagged with @ in captions.",
        mentions,
        link_creators=True,
    )
    add_ranked_section("pois", "Tagged Places", "Venues and landmarks tagged on posts.", pois)
    add_ranked_section("effects", "Effects & Filters", "AR effects used in liked posts.", effects)

    cooc_map = _as_dict(analytics.get("cooccurrence"))
    cooc = _as_list(cooc_map.get("topTopicPairs"))
    if cooc:
        cooc_items = []
        for pair in cooc:
            if isinstance(pair, Mapping) and pair.get("a") and pair.get("b"):
                cnt = _as_int(pair.get("count"), 0) or 0
                if cnt > 0:
                    cooc_items.append((f"{pair['a']} + {pair['b']}", cnt))
        if cooc_items:
            nav_links.append(("cooccurrence", "Topic Pairs"))
            sections.append(
                _section(
                    "Topic Pairs",
                    "Topics that most frequently appeared together on the same post.",
                    _bars(cooc_items[:top_n]),
                    section_id="cooccurrence",
                )
            )

    # Include export-only personal sections when explicitly requested OR when running export-only.
    if export_data and (include_export or not has_scraped):
        export_sections, export_nav = _build_export_sections(export_data, top_n, embedded_tables)
        if export_sections:
            nav_links.extend(export_nav)
            sections.extend(export_sections)

    date_span = ""
    if overview.get("dateMin") and overview.get("dateMax"):
        date_span = f" ({overview['dateMin']} to {overview['dateMax']})"
    subtitle = (
        f"What you watch, going by the posts you liked{date_span}."
        if has_scraped
        else "Activity summary built directly from your TikTok data export."
    )
    nav_html = "".join(
        f'<a href="#{html.escape(sid)}">{html.escape(label)}</a>' for sid, label in nav_links
    )
    stats_html = f'<div class="stats">\n{"".join(stats)}\n</div>' if stats else ""
    script_hash = base64.b64encode(hashlib.sha256(_SCRIPT.encode("utf-8")).digest()).decode("ascii")
    replacements = {
        "__SCRIPT_HASH__": f"sha256-{script_hash}",
        "__SUBTITLE__": html.escape(subtitle),
        "__NAV__": nav_html,
        "__STATS__": stats_html,
        "__COVERAGE__": coverage_html,
        "__SECTIONS__": "\n".join(sections),
        "__REPORT_DATA__": _safe_json_for_script({"tables": embedded_tables}),
        "__SCRIPT__": _SCRIPT,
    }
    # Single-pass replacement prevents user content containing marker tokens from being substituted.
    token_re = re.compile("|".join(re.escape(k) for k in replacements))
    return token_re.sub(lambda m: replacements[m.group(0)], _TEMPLATE)


def _atomic_write_html(output: Path, content: str) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        for attempt in range(5):
            try:
                tmp.replace(output)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (2**attempt))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def generate(
    counts_dir: Path,
    output: Path,
    *,
    open_browser: bool,
    top_n: int = TOP_N,
    analytics_path: Path | None = None,
    include_export: bool = False,
) -> bool:
    """Write the report to output. Returns False if there was nothing to put in it."""
    page = build_html(
        counts_dir,
        top_n=top_n,
        analytics_path=analytics_path,
        include_export=include_export,
    )
    if page is None:
        log.error(
            f"There's nothing in {counts_dir} to report on yet. "
            "Run the scrape and post_data_collection.py first."
        )
        return False
    _atomic_write_html(output, page)
    log.info(f"Wrote the report to {output}")
    if open_browser:
        opened = webbrowser.open(output.resolve().as_uri())
        if not opened:
            log.warning(f"Couldn't open a browser automatically. Open {output.resolve()} directly.")
    return True


_SCRIPT = r"""(function() {
  var root = document.documentElement;
  var toggle = document.getElementById("theme-toggle");
  function isDarkNow() {
    var attr = root.getAttribute("data-theme");
    if (attr === "dark") return true;
    if (attr === "light") return false;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  }
  try {
    var saved = localStorage.getItem("tt_report_theme");
    if (saved === "dark" || saved === "light") root.setAttribute("data-theme", saved);
  } catch (e) {}
  if (toggle) {
    toggle.setAttribute("aria-pressed", String(isDarkNow()));
    toggle.addEventListener("click", function() {
      var next = isDarkNow() ? "light" : "dark";
      root.setAttribute("data-theme", next);
      toggle.setAttribute("aria-pressed", String(next === "dark"));
      try { localStorage.setItem("tt_report_theme", next); } catch (e) {}
    });
  }
  var dataEl = document.getElementById("report-data");
  if (!dataEl) return;
  var data = JSON.parse(dataEl.textContent || "{}");
  var tables = data.tables || {};
  var state = {};
  var handleRe = /^[A-Za-z0-9._]{1,64}$/;
  var formulaRe = /^[\t\r\n ]*[=+\-@]|^[\t\r\n]/;

  function getState(id) {
    if (!state[id]) {
      var cfg = tables[id] || {};
      state[id] = { q: "", limit: cfg.defaultLimit || 15 };
    }
    return state[id];
  }

  function renderTable(id) {
    var cfg = tables[id];
    var container = document.querySelector('[data-table="' + id + '"]');
    if (!cfg || !container) return;
    var st = getState(id);
    var q = st.q.toLowerCase();
    var filtered = q ? cfg.rows.filter(function(r) {
      return String(r[0]).toLowerCase().indexOf(q) !== -1;
    }) : cfg.rows;
    var shown = filtered.slice(0, st.limit);
    var top = shown.length ? Math.max(1, shown[0][1]) : 1;
    container.textContent = "";
    if (!shown.length) {
      var p = document.createElement("p");
      p.className = "empty";
      p.textContent = "No matching rows.";
      container.appendChild(p);
    } else {
      shown.forEach(function(pair) {
        var name = String(pair[0]), val = Number(pair[1]) || 0;
        var row = document.createElement("div");
        row.className = "row";
        var lbl = document.createElement("span");
        lbl.className = "label";
        lbl.title = name;
        if (cfg.linkCreators && name !== "Unknown" && handleRe.test(name)) {
          var a = document.createElement("a");
          a.className = "creator-link";
          a.href = "https://www.tiktok.com/@" + encodeURIComponent(name);
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = "@" + name;
          lbl.appendChild(a);
        } else {
          lbl.textContent = name;
        }
        var track = document.createElement("span");
        track.className = "track";
        var fill = document.createElement("span");
        fill.className = "fill";
        fill.style.width = Math.max(0, Math.min(100, (val / top) * 100)).toFixed(1) + "%";
        track.appendChild(fill);
        var cnt = document.createElement("span");
        cnt.className = "count";
        var share = cfg.total ? " \u00b7 " + ((val / cfg.total) * 100).toFixed(1) + "%" : "";
        cnt.textContent = val.toLocaleString() + share;
        row.appendChild(lbl);
        row.appendChild(track);
        row.appendChild(cnt);
        container.appendChild(row);
      });
    }
    var meta = document.querySelector('[data-meta="' + id + '"]');
    if (meta) {
      var totalRows = (!q && cfg.totalRows) ? cfg.totalRows : filtered.length;
      var suffix = "";
      if (cfg.totalRows && cfg.totalRows > cfg.rows.length) {
        var topStr = cfg.rows.length.toLocaleString();
        var totStr = cfg.totalRows.toLocaleString();
        suffix = q
          ? " (searched top " + topStr + " of " + totStr + ")"
          : " (top " + topStr + " searchable)";
      }
      meta.textContent = "Showing " + shown.length + " of " + totalRows.toLocaleString() + suffix;
    }
  }

  document.querySelectorAll("[data-search]").forEach(function(input) {
    var id = input.getAttribute("data-search");
    input.addEventListener("input", function() {
      getState(id).q = input.value;
      renderTable(id);
    });
  });
  document.querySelectorAll("[data-limit]").forEach(function(btn) {
    btn.addEventListener("click", function() {
      var id = btn.getAttribute("data-limit");
      getState(id).limit = Number(btn.getAttribute("data-n")) || 15;
      document.querySelectorAll('[data-limit="' + id + '"]').forEach(function(b) {
        b.setAttribute("aria-pressed", String(b === btn));
      });
      renderTable(id);
    });
  });
  document.querySelectorAll("[data-csv]").forEach(function(btn) {
    btn.addEventListener("click", function() {
      var id = btn.getAttribute("data-csv");
      var cfg = tables[id];
      if (!cfg) return;
      var lines = ["name,count"].concat(cfg.rows.map(function(r) {
        var cell = String(r[0]);
        if (formulaRe.test(cell)) cell = "'" + cell;
        return '"' + cell.replace(/"/g, '""') + '",' + r[1];
      }));
      var blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = id + ".csv";
      a.click();
      setTimeout(function() { URL.revokeObjectURL(a.href); }, 1000);
    });
  });
})();"""

_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
  content="default-src 'none'; style-src 'unsafe-inline'; script-src '__SCRIPT_HASH__';
    img-src data:;">
<title>TikTok Activity Report</title>
<style>
  :root { --bg:#f6f7f9; --card:#fff; --ink:#1a1d21; --muted:#59606b;
          --track:#eceef1; --accent:#d91b42; --border:#e6e8eb; --chip:#f1f3f6; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#0e0f11; --card:#17191c; --ink:#f2f3f5; --muted:#9aa1a9;
            --track:#25282c; --accent:#ff4d6d; --border:#25282c; --chip:#22262b; }
  }
  :root[data-theme="light"] { --bg:#f6f7f9; --card:#fff; --ink:#1a1d21; --muted:#59606b;
          --track:#eceef1; --accent:#d91b42; --border:#e6e8eb; --chip:#f1f3f6; }
  :root[data-theme="dark"] { --bg:#0e0f11; --card:#17191c; --ink:#f2f3f5; --muted:#9aa1a9;
          --track:#25282c; --accent:#ff4d6d; --border:#25282c; --chip:#22262b; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--ink);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    line-height:1.5; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  .wrap { max-width:920px; margin:0 auto; padding:32px 20px 64px; }
  header { display:flex; justify-content:space-between; align-items:flex-start; gap:16px;
    flex-wrap:wrap; margin-bottom:18px; }
  header h1 { font-size:1.75rem; margin:0 0 4px; }
  header p { color:var(--muted); margin:0; }
  .theme-btn { background:var(--card); color:var(--ink); border:1px solid var(--border);
    border-radius:8px; padding:7px 12px; font-size:.82rem; cursor:pointer; }
  .jump-nav { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:22px; }
  .jump-nav a { font-size:.8rem; color:var(--muted); background:var(--card);
    border:1px solid var(--border); border-radius:999px; padding:4px 11px; }
  .jump-nav a:hover { color:var(--ink); border-color:var(--accent); text-decoration:none; }
  .stats { display:flex; flex-wrap:wrap; gap:12px; margin-bottom:20px; }
  .stat { flex:1 1 155px; background:var(--card); border:1px solid var(--border);
    border-radius:12px; padding:15px 16px; }
  .stat .num { font-size:1.55rem; font-weight:700; line-height:1.2; }
  .stat .lbl { color:var(--muted); font-size:.82rem; margin-top:2px; }
  .coverage { background:var(--card); border:1px solid var(--border); border-radius:12px;
    padding:16px 20px; margin-bottom:18px; }
  .cov-head { display:flex; justify-content:space-between; gap:12px; font-size:.9rem;
    margin-bottom:8px; flex-wrap:wrap; }
  .cov-head span { color:var(--muted); }
  .cov-note { color:var(--muted); font-size:.82rem; margin:8px 0 0; }
  .cov-note code { background:var(--chip); padding:1px 5px; border-radius:4px; font-size:.8rem; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px;
    padding:20px 22px; margin-bottom:18px; }
  .card h2 { font-size:1.12rem; margin:0 0 2px; }
  .card h3 { font-size:.92rem; margin:14px 0 8px; color:var(--muted); text-transform:uppercase;
    letter-spacing:.03em; }
  .card .sub { color:var(--muted); font-size:.85rem; margin:0 0 14px; }
  .footnote { color:var(--muted); font-size:.8rem; margin:12px 0 0; }
  .table-controls { display:flex; flex-wrap:wrap; gap:8px; align-items:center;
    margin-bottom:12px; }
  .table-controls-compact { justify-content:flex-end; margin-bottom:8px; }
  .search { flex:1 1 180px; background:var(--bg); color:var(--ink);
    border:1px solid var(--border); border-radius:8px; padding:6px 10px; font-size:.85rem; }
  .row-meta { color:var(--muted); font-size:.78rem; }
  .btn-group { display:flex; gap:6px; flex-wrap:wrap; }
  .btn { background:var(--chip); color:var(--ink); border:1px solid var(--border);
    border-radius:6px; padding:4px 9px; font-size:.78rem; cursor:pointer; }
  .btn:hover, .btn[aria-pressed="true"] { border-color:var(--accent); }
  /* One grid for the whole card, so the bars line up however wide the counts get. */
  .bars { display:grid; grid-template-columns:minmax(0,1.2fr) 2fr auto; align-items:center;
    gap:8px 12px; font-size:.9rem; }
  .row { display:contents; }
  .label { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .creator-link { color:var(--ink); }
  .creator-link:hover { color:var(--accent); }
  .track { background:var(--track); border-radius:999px; height:9px; overflow:hidden; }
  .fill { display:block; height:100%; background:var(--accent); border-radius:999px;
    print-color-adjust:exact; -webkit-print-color-adjust:exact; }
  .count { color:var(--muted); font-variant-numeric:tabular-nums; white-space:nowrap;
    text-align:right; }
  .table-scroll { overflow-x:auto; }
  .data-table { width:100%; border-collapse:collapse; font-size:.86rem; }
  .data-table th, .data-table td { text-align:left; padding:7px 8px;
    border-bottom:1px solid var(--border); }
  .data-table th { color:var(--muted); font-weight:600; font-size:.78rem;
    text-transform:uppercase; letter-spacing:.03em; }
  .num-cell { text-align:right !important; font-variant-numeric:tabular-nums; white-space:nowrap; }
  .muted-cell { color:var(--muted); white-space:nowrap; font-size:.8rem; }
  .badge { display:inline-block; font-size:.7rem; padding:1px 6px; border-radius:999px;
    background:var(--accent); color:#fff; margin-left:4px; vertical-align:middle; }
  .badge-muted { background:var(--chip); color:var(--muted); border:1px solid var(--border); }
  .chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:10px; }
  .chip { background:var(--chip); border:1px solid var(--border); border-radius:999px;
    padding:3px 10px; font-size:.78rem; color:var(--ink); }
  .chart-wrap { margin-bottom:16px; }
  .chart-wrap svg { width:100%; height:auto; display:block; }
  .svg-bar { fill:var(--accent); opacity:.88; }
  .svg-bar:hover { opacity:1; }
  .svg-grid { stroke:var(--border); stroke-width:1; }
  .svg-grid-mid { stroke-dasharray:3 3; }
  .svg-lbl { fill:var(--muted); font-size:10px; }
  .legend { display:flex; flex-wrap:wrap; gap:12px; font-size:.8rem; margin-bottom:8px; }
  .legend-item { display:inline-flex; align-items:center; gap:5px; }
  .swatch { width:10px; height:10px; border-radius:2px; display:inline-block; }
  .hl-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(240px,1fr)); gap:12px; }
  .hl-card { background:var(--bg); border:1px solid var(--border); border-radius:10px;
    padding:12px 14px; display:flex; flex-direction:column; gap:4px; }
  .hl-tag { font-size:.74rem; text-transform:uppercase; letter-spacing:.04em; color:var(--accent);
    font-weight:700; }
  .hl-metric { font-size:1.05rem; font-weight:700; }
  .hl-author { font-size:.84rem; color:var(--muted); }
  .hl-desc { font-size:.82rem; margin:4px 0 6px; color:var(--ink); overflow-wrap:anywhere; }
  .hl-link { font-size:.8rem; margin-top:auto; font-weight:600; }
  .empty { color:var(--muted); font-style:italic; }
  footer { color:var(--muted); font-size:.8rem; text-align:center; margin-top:32px; }
  @media print {
    :root, :root[data-theme="dark"] { --bg:#fff; --card:#fff; --ink:#111; --muted:#555;
      --track:#e5e7eb; --accent:#d91b42; --border:#d1d5db; --chip:#f3f4f6; }
    .theme-btn, .jump-nav, .table-controls { display:none !important; }
    .card { break-inside:avoid; }
  }
</style>
</head>
<body>
<div class="wrap">
<header>
  <div>
    <h1>Your TikTok Activity</h1>
    <p>__SUBTITLE__</p>
  </div>
  <button type="button" class="theme-btn" id="theme-toggle" aria-pressed="false">
    Toggle theme
  </button>
</header>
<nav class="jump-nav" aria-label="Report sections">__NAV__</nav>
<main>
__STATS__
__COVERAGE__
__SECTIONS__
</main>
<footer>
  Built locally on your computer from your TikTok data export. No external requests are made.
</footer>
</div>
<script type="application/json" id="report-data">__REPORT_DATA__</script>
<script type="text/javascript">__SCRIPT__</script>
</body>
</html>
"""


def _positive_int(value: str) -> int:
    num = int(value)
    if num < 1:
        raise argparse.ArgumentTypeError(f"needs to be 1 or more, got {value!r}")
    return num


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--counts-dir",
        default=str(DEFAULT_COUNTS_DIR),
        help="the JSON tables from the count step (default %(default)s)",
    )
    parser.add_argument(
        "--output", default=str(DEFAULT_OUTPUT), help="where the page goes (default %(default)s)"
    )
    parser.add_argument(
        "--top-n",
        type=_positive_int,
        default=TOP_N,
        help="rows shown by default in each ranked section (default %(default)s)",
    )
    parser.add_argument(
        "--analytics",
        help="optional path to analytics_summary.json (defaults to sibling of --counts-dir)",
    )
    parser.add_argument(
        "--include-export",
        action="store_true",
        help="include private account export sections (searches, watch history, following) in HTML",
    )
    parser.add_argument("--open", action="store_true", help="open the page in your browser")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    written = generate(
        Path(args.counts_dir),
        Path(args.output),
        open_browser=args.open,
        top_n=args.top_n,
        analytics_path=Path(args.analytics) if args.analytics else None,
        include_export=args.include_export,
    )
    if not written:
        sys.exit(1)


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    main()
