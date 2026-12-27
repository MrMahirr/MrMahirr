"""Generate a deterministic, CSS-animated isometric contribution city SVG."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.request
from xml.sax.saxutils import escape

GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
REQUEST_TIMEOUT_SECONDS = 30

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
            weekday
          }
        }
      }
    }
  }
}
""".strip()

VIEWBOX_WIDTH = 1200.0
VIEWBOX_HEIGHT = 460.0

CITY_LEFT = 88.0
CITY_MAX_RIGHT = 976.0
CITY_TOP = 34.0
CITY_BOTTOM = 424.0
MAX_BUILDING_HEIGHT = 90.0
MIN_NONZERO_HEIGHT = 3.0
BEACON_PAD = 14.0
MIN_GRID_WEEKS = 53
DAYS_PER_WEEK = 7

BASE_WX = 15.0
BASE_WY = -4.3
BASE_DX = 11.5
BASE_DY = 8.4
TILE_SCALE = 0.80
HALF_TILE = TILE_SCALE / 2.0

RISE_TOTAL_SECONDS = 2.95
RISE_DURATION_SECONDS = 0.70
WAVE_DURATION_SECONDS = 8.0
WAVE_START_SECONDS = 3.0

TURKISH_MONTHS: tuple[str, ...] = (
    "",
    "Ocak",
    "Şubat",
    "Mart",
    "Nisan",
    "Mayıs",
    "Haziran",
    "Temmuz",
    "Ağustos",
    "Eylül",
    "Ekim",
    "Kasım",
    "Aralık",
)

DISPLAY_FONT = '"Tektur","DejaVu Sans",Verdana,sans-serif'
MONO_FONT = '"Martian Mono",ui-monospace,"DejaVu Sans Mono",Menlo,Consolas,monospace'


class GraphQLError(RuntimeError):
    """Raised when the GitHub GraphQL API returns an error or missing data."""


@dataclass(frozen=True)
class Day:
    date: str
    count: int
    week_index: int
    weekday: int


@dataclass(frozen=True)
class Stats:
    total: int
    longest_streak: int
    busiest: Day | None


@dataclass(frozen=True)
class Projection:
    origin_x: float
    origin_y: float
    wx: float
    wy: float
    dx: float
    dy: float
    left_offset: tuple[float, float]
    front_offset: tuple[float, float]
    right_offset: tuple[float, float]
    back_offset: tuple[float, float]


def fetch_calendar(login: str, token: str) -> dict[str, Any]:
    """Fetch a user's GitHub contribution calendar via GraphQL."""
    if not login.strip():
        raise ValueError("GitHub login must not be empty.")
    if not token:
        raise ValueError("GitHub token is required.")

    body = json.dumps(
        {"query": GRAPHQL_QUERY, "variables": {"login": login}}
    ).encode("utf-8")
    request = urllib.request.Request(
        GRAPHQL_ENDPOINT,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "contribution-city",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise GraphQLError(
            f"GitHub GraphQL HTTP error {exc.code}: {exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise GraphQLError(f"GitHub GraphQL network error: {exc.reason}") from exc

    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise GraphQLError(f"Invalid JSON from GitHub GraphQL API: {exc}") from exc

    if not isinstance(payload, dict):
        raise GraphQLError("Unexpected non-object response from GitHub GraphQL API.")

    _extract_calendar(payload, login=login)
    return payload


def _extract_calendar(
    payload: Mapping[str, Any], login: str | None = None
) -> Mapping[str, Any]:
    """Validate a GraphQL payload and return its contributionCalendar mapping."""
    errors = payload.get("errors")
    if errors:
        if isinstance(errors, list):
            messages = [
                str(err.get("message", err)) if isinstance(err, Mapping) else str(err)
                for err in errors
            ]
        else:
            messages = [str(errors)]
        raise GraphQLError(f"GitHub GraphQL error: {'; '.join(messages)}")

    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise GraphQLError("GitHub GraphQL response missing 'data' object.")

    user = data.get("user")
    if not isinstance(user, Mapping):
        target = f" '{login}'" if login else ""
        raise GraphQLError(f"GitHub user{target} not found.")

    collection = user.get("contributionsCollection")
    if not isinstance(collection, Mapping):
        raise GraphQLError("GitHub response missing 'contributionsCollection'.")

    calendar = collection.get("contributionCalendar")
    if not isinstance(calendar, Mapping):
        raise GraphQLError("GitHub response missing 'contributionCalendar'.")

    return calendar


def parse_days(payload: Mapping[str, Any]) -> list[Day]:
    """Parse GraphQL contribution calendar weeks into a flat list of Day records."""
    calendar = _extract_calendar(payload)
    weeks = calendar.get("weeks")
    if not isinstance(weeks, list):
        raise GraphQLError("GitHub contribution calendar missing 'weeks' list.")

    days: list[Day] = []
    for week_index, week in enumerate(weeks):
        if not isinstance(week, Mapping):
            continue
        raw_days = week.get("contributionDays")
        if not isinstance(raw_days, list):
            continue
        for entry in raw_days:
            if not isinstance(entry, Mapping):
                continue
            day_date = str(entry["date"])
            count = int(entry["contributionCount"])
            if "weekday" in entry and entry["weekday"] is not None:
                weekday = int(entry["weekday"])
            else:
                weekday = (date.fromisoformat(day_date).weekday() + 1) % 7
            days.append(
                Day(
                    date=day_date,
                    count=max(0, count),
                    week_index=week_index,
                    weekday=weekday,
                )
            )
    return days


def official_total(payload: Mapping[str, Any], fallback: int) -> int:
    """Return GitHub's own yearly total, which can differ slightly from the daily sum."""
    total = _extract_calendar(payload).get("totalContributions")
    return total if isinstance(total, int) else fallback


def compute_stats(days: Sequence[Day]) -> Stats:
    """Compute total contributions, longest positive streak, and busiest day."""
    if not days:
        return Stats(total=0, longest_streak=0, busiest=None)

    ordered = sorted(days, key=lambda d: (date.fromisoformat(d.date), d.week_index, d.weekday))
    total = sum(d.count for d in ordered)

    busiest: Day | None = None
    counts_by_date: dict[date, int] = {}
    for day in ordered:
        parsed_date = date.fromisoformat(day.date)
        counts_by_date[parsed_date] = counts_by_date.get(parsed_date, 0) + day.count
        if day.count > 0 and (busiest is None or day.count > busiest.count):
            busiest = day

    longest_streak = 0
    current_streak = 0
    previous_date: date | None = None
    for current_date in sorted(counts_by_date):
        if counts_by_date[current_date] > 0:
            if previous_date is not None and current_date == previous_date + timedelta(days=1):
                current_streak += 1
            else:
                current_streak = 1
            if current_streak > longest_streak:
                longest_streak = current_streak
        else:
            current_streak = 0
        previous_date = current_date

    return Stats(total=total, longest_streak=longest_streak, busiest=busiest)


def _format_turkish_date(iso_date: str) -> str:
    parsed = date.fromisoformat(iso_date)
    return f"{parsed.day} {TURKISH_MONTHS[parsed.month]}"


def _fmt(value: float) -> str:
    rounded = round(value, 1)
    if rounded == 0.0:
        return "0"
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.1f}"


def _points(coords: Sequence[tuple[float, float]]) -> str:
    return " ".join(f"{_fmt(x)},{_fmt(y)}" for x, y in coords)


def _compute_projection(grid_weeks: int) -> Projection:
    """Compute an isometric projection scaled dynamically to fit all bars inside the panel."""
    lx0 = (-BASE_WX - BASE_DX) * HALF_TILE
    ly0 = (-BASE_WY - BASE_DY) * HALF_TILE
    fx0 = (-BASE_WX + BASE_DX) * HALF_TILE
    fy0 = (-BASE_WY + BASE_DY) * HALF_TILE
    rx0 = (BASE_WX + BASE_DX) * HALF_TILE
    ry0 = (BASE_WY + BASE_DY) * HALF_TILE
    bx0 = (BASE_WX - BASE_DX) * HALF_TILE
    by0 = (BASE_WY - BASE_DY) * HALF_TILE

    min_x = math.inf
    max_x = -math.inf
    min_y = math.inf
    max_y = -math.inf
    corner_offsets = ((lx0, ly0), (fx0, fy0), (rx0, ry0), (bx0, by0))

    for w in range(grid_weeks):
        for d in range(DAYS_PER_WEEK):
            cx = w * BASE_WX + d * BASE_DX
            cy = w * BASE_WY + d * BASE_DY
            for ox, oy in corner_offsets:
                px = cx + ox
                py = cy + oy
                if px < min_x:
                    min_x = px
                if px > max_x:
                    max_x = px
                if py < min_y:
                    min_y = py
                if py > max_y:
                    max_y = py

    raw_width = max_x - min_x
    raw_floor_height = max_y - min_y
    avail_width = CITY_MAX_RIGHT - CITY_LEFT
    avail_floor_height = (CITY_BOTTOM - CITY_TOP) - (MAX_BUILDING_HEIGHT + BEACON_PAD)
    scale = min(avail_width / raw_width, avail_floor_height / raw_floor_height)

    city_width = raw_width * scale
    total_height = raw_floor_height * scale + MAX_BUILDING_HEIGHT + BEACON_PAD
    extra_y = (CITY_BOTTOM - CITY_TOP) - total_height

    origin_x = CITY_LEFT + (avail_width - city_width) / 2.0 - min_x * scale
    origin_y = (
        CITY_TOP
        + MAX_BUILDING_HEIGHT
        + BEACON_PAD
        + extra_y / 2.0
        - min_y * scale
    )

    return Projection(
        origin_x=origin_x,
        origin_y=origin_y,
        wx=BASE_WX * scale,
        wy=BASE_WY * scale,
        dx=BASE_DX * scale,
        dy=BASE_DY * scale,
        left_offset=(lx0 * scale, ly0 * scale),
        front_offset=(fx0 * scale, fy0 * scale),
        right_offset=(rx0 * scale, ry0 * scale),
        back_offset=(bx0 * scale, by0 * scale),
    )


def _bar_height(count: int, max_count: int) -> float:
    if count <= 0 or max_count <= 0:
        return 0.0
    raw = MAX_BUILDING_HEIGHT * math.sqrt(count / max_count)
    return min(MAX_BUILDING_HEIGHT, max(MIN_NONZERO_HEIGHT, raw))


def _level_class(count: int, max_count: int, is_busiest: bool) -> str:
    if is_busiest:
        return "lb"
    ratio = count / max_count if max_count > 0 else 0.0
    if ratio <= 0.25:
        return "l1"
    if ratio <= 0.55:
        return "l2"
    return "l3"


def _render_building(
    day: Day,
    proj: Projection,
    max_count: int,
    is_busiest: bool,
) -> list[str]:
    cx = proj.origin_x + day.week_index * proj.wx + day.weekday * proj.dx
    cy = proj.origin_y + day.week_index * proj.wy + day.weekday * proj.dy

    lb = (cx + proj.left_offset[0], cy + proj.left_offset[1])
    fb = (cx + proj.front_offset[0], cy + proj.front_offset[1])
    rb = (cx + proj.right_offset[0], cy + proj.right_offset[1])
    bb = (cx + proj.back_offset[0], cy + proj.back_offset[1])

    if day.count <= 0:
        return [f'<polygon class="t0" points="{_points((bb, rb, fb, lb))}"/>']

    height = _bar_height(day.count, max_count)
    lt = (lb[0], lb[1] - height)
    ft = (fb[0], fb[1] - height)
    rt = (rb[0], rb[1] - height)
    bt = (bb[0], bb[1] - height)
    level = _level_class(day.count, max_count, is_busiest)

    lines = [
        '<g class="b">',
        f'<polygon class="{level}l" points="{_points((lt, ft, fb, lb))}"/>',
        f'<polygon class="{level}r" points="{_points((ft, rt, rb, fb))}"/>',
        f'<polygon class="{level}t" points="{_points((bt, rt, ft, lt))}"/>',
        "</g>",
    ]
    if is_busiest:
        bx = _fmt(cx)
        by = _fmt(cy - height)
        lines.append(
            f'<g class="beacon-appear bd">'
            f'<g class="beacon">'
            f'<circle cx="{bx}" cy="{by}" r="16" fill="url(#beacon-glow)"/>'
            f'<circle cx="{bx}" cy="{by}" r="6" fill="none" stroke="#ffb648" stroke-width="1"/>'
            f"</g>"
            f'<circle cx="{bx}" cy="{by}" r="2.6" fill="#fff2cf"/>'
            f"</g>"
        )
    return lines


def _build_style(
    week_indices: Sequence[int],
    grid_weeks: int,
    busiest_week: int | None,
) -> str:
    rise_span = max(0.0, RISE_TOTAL_SECONDS - RISE_DURATION_SECONDS)
    rise_step = rise_span / max(1, grid_weeks - 1) if grid_weeks > 1 else 0.0
    wave_step = WAVE_DURATION_SECONDS / max(1, grid_weeks)

    delay_rules: list[str] = []
    for week_index in week_indices:
        rise_delay = week_index * rise_step
        wave_delay = WAVE_START_SECONDS + week_index * wave_step
        delay_rules.append(
            f".w{week_index} {{ animation-delay: {wave_delay:.2f}s; }}"
        )
        delay_rules.append(
            f".w{week_index} .b {{ animation-delay: {rise_delay:.2f}s; }}"
        )

    if busiest_week is not None:
        beacon_delay = busiest_week * rise_step + RISE_DURATION_SECONDS * 0.75
        delay_rules.append(f".bd {{ animation-delay: {beacon_delay:.2f}s; }}")

    delays_css = "\n    ".join(delay_rules)

    return f"""    .display {{ font-family: {DISPLAY_FONT}; }}
    .mono {{ font-family: {MONO_FONT}; }}
    .txt-main {{ fill: #e9ecff; }}
    .txt-muted {{ fill: #9ba3c8; }}
    .txt-cyan {{ fill: #62f0ff; }}
    .txt-amber {{ fill: #ffb648; }}
    .title-main {{ font-family: {DISPLAY_FONT}; font-size: 36px; font-weight: 700; fill: #e9ecff; letter-spacing: 0.03em; }}
    .title-sub {{ font-family: {MONO_FONT}; font-size: 20px; font-weight: 400; fill: #9ba3c8; }}
    .stat-label {{ font-family: {MONO_FONT}; font-size: 20px; font-weight: 400; fill: #9ba3c8; text-anchor: end; }}
    .stat-total {{ font-family: {DISPLAY_FONT}; font-size: 32px; font-weight: 700; fill: #62f0ff; text-anchor: end; }}
    .stat-val {{ font-family: {DISPLAY_FONT}; font-size: 24px; font-weight: 600; fill: #e9ecff; text-anchor: end; }}
    .stat-peak {{ font-family: {MONO_FONT}; font-size: 20px; font-weight: 500; fill: #ffb648; text-anchor: end; }}
    .t0 {{ fill: #10152a; stroke: #242c4f; stroke-width: 0.6; }}
    .l1t {{ fill: #3c4673; stroke: #3c4673; stroke-width: 0.3; stroke-linejoin: round; }}
    .l1l {{ fill: #272e50; stroke: #272e50; stroke-width: 0.3; stroke-linejoin: round; }}
    .l1r {{ fill: #191e38; stroke: #191e38; stroke-width: 0.3; stroke-linejoin: round; }}
    .l2t {{ fill: #9a86ff; stroke: #9a86ff; stroke-width: 0.3; stroke-linejoin: round; }}
    .l2l {{ fill: #6b58c8; stroke: #6b58c8; stroke-width: 0.3; stroke-linejoin: round; }}
    .l2r {{ fill: #463890; stroke: #463890; stroke-width: 0.3; stroke-linejoin: round; }}
    .l3t {{ fill: #62f0ff; stroke: #62f0ff; stroke-width: 0.3; stroke-linejoin: round; }}
    .l3l {{ fill: #2eaac0; stroke: #2eaac0; stroke-width: 0.3; stroke-linejoin: round; }}
    .l3r {{ fill: #1b6c80; stroke: #1b6c80; stroke-width: 0.3; stroke-linejoin: round; }}
    .lbt {{ fill: #ffb648; stroke: #ffb648; stroke-width: 0.3; stroke-linejoin: round; }}
    .lbl {{ fill: #c77d1c; stroke: #c77d1c; stroke-width: 0.3; stroke-linejoin: round; }}
    .lbr {{ fill: #824f0c; stroke: #824f0c; stroke-width: 0.3; stroke-linejoin: round; }}
    .bracket {{ fill: none; stroke: #8ca0ff; stroke-opacity: 0.28; stroke-width: 1.25; stroke-linecap: square; }}
    .rule-base {{ stroke: #8ca0ff; stroke-opacity: 0.24; stroke-width: 1; }}
    .rule-accent {{ stroke: #62f0ff; stroke-width: 2; stroke-linecap: round; }}
    .fade {{ opacity: 1; animation: fadeIn 0.55s ease-out 0.05s backwards; }}
    .w {{ animation: wave {WAVE_DURATION_SECONDS:.0f}s ease-in-out infinite; }}
    .b {{ transform-box: fill-box; transform-origin: bottom; animation: rise {RISE_DURATION_SECONDS:.2f}s cubic-bezier(0.22, 1, 0.36, 1) backwards; }}
    .beacon-appear {{ opacity: 1; animation: fadeIn 0.4s ease-out backwards; }}
    .beacon {{ opacity: 0.85; animation: beaconPulse 2.6s ease-in-out 3.0s infinite; }}
    {delays_css}
    @keyframes fadeIn {{
      from {{ opacity: 0; }}
      to {{ opacity: 1; }}
    }}
    @keyframes rise {{
      from {{ transform: scaleY(0); }}
      to {{ transform: scaleY(1); }}
    }}
    @keyframes wave {{
      0%, 100% {{ filter: brightness(1); }}
      10% {{ filter: brightness(1.42); }}
      24% {{ filter: brightness(1); }}
    }}
    @keyframes beaconPulse {{
      0%, 100% {{ opacity: 0.38; }}
      50% {{ opacity: 1; }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      .fade, .w, .b, .beacon-appear, .beacon {{
        animation: none !important;
        transform: none !important;
        filter: none !important;
        opacity: 1 !important;
      }}
      .beacon {{ opacity: 0.8 !important; }}
    }}"""


def _build_desc(stats: Stats) -> str:
    if stats.busiest is None:
        return (
            f"Son 1 yılda toplam {stats.total} katkı. "
            "Her bina bir günü temsil eder."
        )
    busiest_date = _format_turkish_date(stats.busiest.date)
    return (
        f"Son 1 yılda toplam {stats.total} katkı. "
        f"En uzun seri {stats.longest_streak} gün, "
        f"en yoğun gün {busiest_date} ({stats.busiest.count} katkı). "
        "Her bina bir günü temsil eder."
    )


def render_svg(days: Sequence[Day], stats: Stats) -> str:
    """Render a deterministic 1200x460 isometric contribution city SVG."""
    grid_weeks = max(
        MIN_GRID_WEEKS,
        max((day.week_index for day in days), default=-1) + 1,
    )
    proj = _compute_projection(grid_weeks)
    max_count = max((day.count for day in days), default=0)

    weeks_map: dict[int, list[Day]] = {}
    for day in days:
        weeks_map.setdefault(day.week_index, []).append(day)

    week_indices = sorted(weeks_map.keys(), reverse=True)
    busiest_week = stats.busiest.week_index if stats.busiest is not None else None

    city_lines: list[str] = []
    for week_index in week_indices:
        week_days = sorted(weeks_map[week_index], key=lambda d: d.weekday)
        city_lines.append(f'<g class="w w{week_index}">')
        for day in week_days:
            is_busiest = stats.busiest is not None and day == stats.busiest
            city_lines.extend(
                _render_building(day, proj, max_count, is_busiest)
            )
        city_lines.append("</g>")

    busiest_text = (
        f"{_format_turkish_date(stats.busiest.date)} · {stats.busiest.count}"
        if stats.busiest is not None
        else "—"
    )
    title_text = escape("Katkı şehri")
    desc_text = escape(_build_desc(stats))
    style_text = _build_style(sorted(weeks_map.keys()), grid_weeks, busiest_week)
    city_svg = "\n    ".join(city_lines)

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {int(VIEWBOX_WIDTH)} {int(VIEWBOX_HEIGHT)}" width="{int(VIEWBOX_WIDTH)}" height="{int(VIEWBOX_HEIGHT)}" role="img" aria-labelledby="title desc">
  <title id="title">{title_text}</title>
  <desc id="desc">{desc_text}</desc>
  <style>
{style_text}
  </style>
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#05060d"/>
      <stop offset="55%" stop-color="#060814"/>
      <stop offset="100%" stop-color="#080a1c"/>
    </linearGradient>
    <radialGradient id="ambient-left" cx="18%" cy="38%" r="48%">
      <stop offset="0%" stop-color="#9a86ff" stop-opacity="0.065"/>
      <stop offset="100%" stop-color="#05060d" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="ambient-right" cx="76%" cy="56%" r="44%">
      <stop offset="0%" stop-color="#62f0ff" stop-opacity="0.055"/>
      <stop offset="100%" stop-color="#080a1c" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="beacon-glow" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#ffb648" stop-opacity="0.72"/>
      <stop offset="40%" stop-color="#ffb648" stop-opacity="0.28"/>
      <stop offset="100%" stop-color="#ffb648" stop-opacity="0"/>
    </radialGradient>
    <pattern id="grid-dots" width="24" height="24" patternUnits="userSpaceOnUse">
      <circle cx="12" cy="12" r="0.9" fill="#8ca0ff" fill-opacity="0.24"/>
    </pattern>
    <radialGradient id="grid-fade" cx="540" cy="230" r="460" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.85"/>
      <stop offset="65%" stop-color="#ffffff" stop-opacity="0.35"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </radialGradient>
    <mask id="grid-mask">
      <rect x="0" y="0" width="1200" height="460" fill="url(#grid-fade)"/>
    </mask>
  </defs>
  <rect x="0.8" y="0.8" width="1198.5" height="458.5" rx="21.3" fill="url(#bg)" stroke="#8ca0ff" stroke-opacity="0.22" stroke-width="1.5"/>
  <rect x="1.5" y="1.5" width="1197" height="457" rx="20.5" fill="url(#ambient-left)"/>
  <rect x="1.5" y="1.5" width="1197" height="457" rx="20.5" fill="url(#ambient-right)"/>
  <rect x="1.5" y="1.5" width="1197" height="457" rx="20.5" fill="url(#grid-dots)" mask="url(#grid-mask)"/>
  <g class="fade bracket">
    <path d="M 28 40 L 28 28 L 40 28"/>
    <path d="M 1160 28 L 1172 28 L 1172 40"/>
    <path d="M 28 420 L 28 432 L 40 432"/>
    <path d="M 1160 432 L 1172 432 L 1172 420"/>
  </g>
  <g id="city">
    {city_svg}
  </g>
  <g id="heading" class="fade">
    <text x="56" y="82" class="title-main">Katkı şehri</text>
    <text x="56" y="118" class="title-sub">Her bina bir gün</text>
    <line x1="56" y1="136" x2="250" y2="136" class="rule-base"/>
    <line x1="56" y1="136" x2="112" y2="136" class="rule-accent"/>
  </g>
  <g id="stats" class="fade">
    <text x="1146" y="246" class="stat-total">{escape(str(stats.total))}</text>
    <text x="1146" y="272" class="stat-label">katkı · son 1 yıl</text>
    <text x="1146" y="318" class="stat-val">{escape(f"{stats.longest_streak} gün")}</text>
    <text x="1146" y="344" class="stat-label">en uzun seri</text>
    <text x="1146" y="386" class="stat-peak">{escape(busiest_text)}</text>
    <text x="1146" y="412" class="stat-label">en yoğun gün</text>
  </g>
</svg>
"""


def _write_atomic(output_path: Path, content: str) -> None:
    """Create parent directories and atomically write content to output_path."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_name = tmp_file.name
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, output_path)
    except BaseException:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render a GitHub contribution calendar as an isometric SVG city."
    )
    parser.add_argument("--login", help="GitHub username (required without --input).")
    parser.add_argument("--output", required=True, help="Output SVG file path.")
    parser.add_argument(
        "--input",
        dest="input_path",
        help="Optional offline JSON file containing a GraphQL response.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    try:
        if args.input_path:
            raw_json = Path(args.input_path).read_text(encoding="utf-8")
            payload = json.loads(raw_json)
            if not isinstance(payload, dict):
                raise GraphQLError("Offline input JSON must be an object.")
        else:
            if not args.login:
                raise ValueError("--login is required when --input is not provided.")
            token = os.environ.get("GITHUB_TOKEN", "")
            if not token:
                raise ValueError("GITHUB_TOKEN environment variable is required.")
            payload = fetch_calendar(args.login, token)

        days = parse_days(payload)
        stats = compute_stats(days)
        stats = replace(stats, total=official_total(payload, stats.total))
        svg = render_svg(days, stats)
        _write_atomic(Path(args.output), svg)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
