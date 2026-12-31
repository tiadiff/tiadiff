#!/usr/bin/env python3
"""Collect GitHub public repository traffic and engagement stats, render
theme-aware SVG cards, and update README.md.

Uses only the Python standard library so automation runs with zero external
dependencies. Daily clone and view counts from GitHub's 14-day Traffic API are
merged monotonically into data/traffic_history.json to build cumulative totals.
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
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "github-profile-public-stats"

STATS_START_MARKER = "<!-- STATS:START -->"
STATS_END_MARKER = "<!-- STATS:END -->"
DEFAULT_EXCLUDE_REPOS = "tiadiff,VIctory-NVIDIA-LowStutter"

MAX_RETRIES = 3
REQUEST_TIMEOUT = 30
FETCH_WORKERS = 6
FEATURED_COUNT = 6
ALWAYS_EXCLUDED = frozenset(DEFAULT_EXCLUDE_REPOS.casefold().split(","))

ITALIAN_MONTHS = (
    "",
    "gennaio",
    "febbraio",
    "marzo",
    "aprile",
    "maggio",
    "giugno",
    "luglio",
    "agosto",
    "settembre",
    "ottobre",
    "novembre",
    "dicembre",
)

ENGLISH_MONTHS = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "card_bg": "#0d1117",
        "card_border": "#30363d",
        "tile_bg": "#161b22",
        "tile_border": "#30363d",
        "divider": "#21262d",
        "pill_bg": "#161b22",
        "pill_border": "#30363d",
        "text_primary": "#f0f6fc",
        "text_secondary": "#c9d1d9",
        "text_muted": "#8b949e",
        "track_bg": "#21262d",
        "accent_blue": "#58a6ff",
        "accent_blue_end": "#1f6feb",
        "accent_green": "#3fb950",
        "accent_green_end": "#238636",
        "accent_amber": "#d29922",
        "accent_purple": "#bc8cff",
        "accent_purple_end": "#8957e5",
        "accent_cyan": "#39c5cf",
    },
    "light": {
        "card_bg": "#ffffff",
        "card_border": "#d0d7de",
        "tile_bg": "#f6f8fa",
        "tile_border": "#d8dee4",
        "divider": "#e5e9ee",
        "pill_bg": "#f6f8fa",
        "pill_border": "#d0d7de",
        "text_primary": "#1f2328",
        "text_secondary": "#32383f",
        "text_muted": "#656d76",
        "track_bg": "#eaeef2",
        "accent_blue": "#0969da",
        "accent_blue_end": "#218bff",
        "accent_green": "#1a7f37",
        "accent_green_end": "#2da44e",
        "accent_amber": "#9a6700",
        "accent_purple": "#8250df",
        "accent_purple_end": "#a475f9",
        "accent_cyan": "#0e7c86",
    },
}


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub API request fails."""

    def __init__(self, status: int, url: str, message: str) -> None:
        super().__init__(f"HTTP {status} for {url}: {message}")
        self.status = status
        self.url = url
        self.api_message = message


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        section = part.strip()
        if 'rel="next"' in section:
            match = re.search(r"<([^>]+)>", section)
            if match:
                return match.group(1)
    return None


def github_get(
    url: str, token: str, *, query: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, str]]:
    """Perform a REST read or a read-only GitHub GraphQL query."""
    request_body = json.dumps(query).encode("utf-8") if query is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {token}",
    }

    if request_body is not None:
        headers["Content-Type"] = "application/json"
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers, data=request_body)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = resp.read().decode("utf-8")
                data = json.loads(body) if body.strip() else None
                return data, resp_headers
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
                message = parsed.get("message", raw)
            except json.JSONDecodeError:
                message = raw or exc.reason

            if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = int(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt
                time.sleep(min(delay, 30))
                continue

            raise GitHubAPIError(exc.code, url, message) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"Network error for {url}: {exc}") from exc

    raise RuntimeError(f"Request failed for {url}: {last_error}")


def github_get_paginated(url: str, token: str) -> list[Any]:
    """Fetch all pages of a list endpoint."""
    results: list[Any] = []
    next_url: str | None = url
    while next_url:
        page, headers = github_get(next_url, token)
        if isinstance(page, list):
            results.extend(page)
        next_url = _parse_next_link(headers.get("link"))
    return results


def fetch_profile_pins(username: str, token: str) -> set[str]:
    """Only read GitHub's real pins. Abort rather than publish duplicates on an API error."""
    request = {
        "query": """query ProfilePins($login: String!) {
            user(login: $login) {
                pinnedItems(first: 6, types: [REPOSITORY]) {
                    nodes { ... on Repository { nameWithOwner } }
                }
            }
        }""",
        "variables": {"login": username},
    }
    payload, _ = github_get(f"{API_BASE}/graphql", token, query=request)
    if not payload or payload.get("errors"):
        raise RuntimeError("Profile pins are unavailable; the published card is unchanged.")
    nodes = payload["data"]["user"]["pinnedItems"]["nodes"]
    return {node["nameWithOwner"].casefold() for node in nodes}


def fetch_public_repos(username: str, token: str, exclude_repos: set[str]) -> list[dict[str, Any]]:
    """Return all active public repositories owned by username, minus exclusions."""
    query = urllib.parse.urlencode({"type": "owner", "per_page": 100, "sort": "full_name"})
    url = f"{API_BASE}/users/{urllib.parse.quote(username)}/repos?{query}"
    raw_repos = github_get_paginated(url, token)

    public_repos: list[dict[str, Any]] = []
    for repo in raw_repos:
        if repo.get("private") is not False or repo.get("disabled", False):
            continue
        owner_login = (repo.get("owner") or {}).get("login", "")
        if owner_login.lower() != username.lower():
            continue
        name = repo.get("name", "")
        if not name or name.casefold() in exclude_repos or name.casefold() in ALWAYS_EXCLUDED:
            continue
        public_repos.append(repo)

    return public_repos


def fetch_private_repos_count(username: str, token: str) -> int | None:
    """Return the count of private repositories owned by username, without storing any names."""
    query = urllib.parse.urlencode(
        {"affiliation": "owner", "visibility": "private", "per_page": 100}
    )
    url = f"{API_BASE}/user/repos?{query}"
    try:
        raw_repos = github_get_paginated(url, token)
    except (GitHubAPIError, RuntimeError):
        return None

    return sum(
        1
        for repo in raw_repos
        if repo.get("private", False)
        and (repo.get("owner") or {}).get("login", "").lower() == username.lower()
    )


def fetch_release_downloads(owner: str, repo_name: str, token: str) -> tuple[int, int, str | None]:
    """Return (releases_count, total_asset_downloads, latest_release_at) for a repository."""
    url = (
        f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
        f"{urllib.parse.quote(repo_name)}/releases?per_page=100"
    )
    releases = [r for r in github_get_paginated(url, token) if not r.get("draft")]
    downloads = 0
    latest_release_at: str | None = None
    for release in releases:
        ts = release.get("published_at") or release.get("created_at")
        if ts and (latest_release_at is None or str(ts) > latest_release_at):
            latest_release_at = str(ts)
        for asset in release.get("assets") or []:
            downloads += int(asset.get("download_count", 0))
    return len(releases), downloads, latest_release_at


def normalize_day(timestamp: str) -> str:
    return timestamp[:10]


def merge_daily_buckets(
    existing: dict[str, dict[str, int]],
    incoming: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, int]], str | None]:
    """Merge GitHub daily traffic buckets using max(), omitting zero-count days."""
    merged: dict[str, dict[str, int]] = {}
    earliest_seen: str | None = None

    for day, values in existing.items():
        count = int(values.get("count", 0))
        uniques = int(values.get("uniques", 0))
        if count > 0 or uniques > 0:
            merged[day] = {"count": count, "uniques": uniques}
        if earliest_seen is None or day < earliest_seen:
            earliest_seen = day

    for item in incoming:
        ts = item.get("timestamp")
        if not ts:
            continue
        day = normalize_day(str(ts))
        if earliest_seen is None or day < earliest_seen:
            earliest_seen = day
        prev = merged.get(day, {"count": 0, "uniques": 0})
        count = max(prev["count"], int(item.get("count", 0)))
        uniques = max(prev["uniques"], int(item.get("uniques", 0)))
        if count > 0 or uniques > 0:
            merged[day] = {"count": count, "uniques": uniques}

    return dict(sorted(merged.items())), earliest_seen


def load_history(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "repos": {}}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        return {"version": 1, "repos": {}}
    data.setdefault("version", 1)
    data.setdefault("repos", {})
    return data


def format_int(value: int) -> str:
    return f"{value:,}"


def _last_sunday_utc(year: int, month: int) -> datetime:
    """Return the last Sunday of the given month at 01:00 UTC (EU DST switch instant)."""
    if month == 12:
        next_month = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        next_month = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    last_day = next_month - timedelta(days=1)
    days_back = (last_day.weekday() + 1) % 7  # Sunday -> 0, Monday -> 1, ...
    switch_date = last_day - timedelta(days=days_back)
    return datetime(switch_date.year, switch_date.month, switch_date.day, 1, 0, tzinfo=timezone.utc)


def to_europe_rome(dt_utc: datetime) -> tuple[datetime, str]:
    """Convert a UTC datetime to Europe/Rome (Amsterdam/Rome) time and return (local_dt, 'GMT+1'|'GMT+2')."""
    utc = dt_utc.astimezone(timezone.utc)
    try:
        local_dt = utc.astimezone(ZoneInfo("Europe/Rome"))
        offset = local_dt.utcoffset() or timedelta(hours=1)
    except ZoneInfoNotFoundError:
        dst_start = _last_sunday_utc(utc.year, 3)
        dst_end = _last_sunday_utc(utc.year, 10)
        offset = timedelta(hours=2) if dst_start <= utc < dst_end else timedelta(hours=1)
        local_dt = utc.astimezone(timezone(offset))

    offset_hours = int(offset.total_seconds() // 3600)
    sign = "+" if offset_hours >= 0 else ""
    return local_dt, f"GMT{sign}{offset_hours}"


def format_timestamps(dt_utc: datetime) -> tuple[str, str]:
    """Return (extended_date_and_rome_time_for_svg, extended_date_and_rome_time_for_readme)."""
    rome_dt, gmt_label = to_europe_rome(dt_utc)
    day = rome_dt.day
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    extended_date = f"{day}{suffix} {ENGLISH_MONTHS[rome_dt.month]} {rome_dt.year}"
    full_label = f"{extended_date} · {rome_dt:%H:%M} {gmt_label}"
    return full_label, full_label


def parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def format_count(value: int, singular: str, plural: str) -> str:
    word = singular if value == 1 else plural
    return f"{format_int(value)} {word}"


def truncate_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def svg_escape(text: str) -> str:
    return html.escape(text, quote=True)


def bar_width(value: int, max_value: int, track_width: int) -> int:
    """Scale downloads logarithmically so one outlier doesn't dwarf the other bars."""
    if value <= 0 or max_value <= 0 or track_width <= 0:
        return 0
    ratio = math.log1p(value) / math.log1p(max_value)
    return min(track_width, max(10, round(track_width * ratio)))


def format_extended_date(raw: str | None) -> str:
    """Format an ISO timestamp as an extended English ordinal date (e.g., 27th December 2026)."""
    if not raw:
        return "—"
    dt = parse_iso_utc(raw)
    day = dt.day
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix} {ENGLISH_MONTHS[dt.month]} {dt.year}"


def _svg_icon_download(x: float, y: float, color: str, size: float = 12) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <path d="M6 1.75v6.25M3.5 5.6 6 8.1l2.5-2.5M2 10.25h8"/>\n'
        "  </g>"
    )


def _svg_icon_clones(x: float, y: float, color: str, size: float = 12) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <rect x="4.2" y="4.2" width="6.2" height="6.2" rx="1.2"/>\n'
        '    <path d="M2.8 7.8H2.2a1 1 0 0 1-1-1V2.2a1 1 0 0 1 1-1h4.6a1 1 0 0 1 1 1v.6"/>\n'
        "  </g>"
    )


def _svg_icon_person(x: float, y: float, color: str, size: float = 12) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <circle cx="6" cy="3.8" r="2.1"/>\n'
        '    <path d="M2.2 10.4c0-1.95 1.65-3.15 3.8-3.15s3.8 1.2 3.8 3.15"/>\n'
        "  </g>"
    )


def _svg_icon_tag(x: float, y: float, color: str, size: float = 12) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <path d="M2 5.9V2.8a.8.8 0 0 1 .8-.8h3.1l4.15 4.15a.8.8 0 0 1 0 1.13L7.28 10.05a.8.8 0 0 1-1.13 0L2 5.9Z"/>\n'
        f'    <circle cx="4.4" cy="4.4" r="0.65" fill="{color}" stroke="none"/>\n'
        "  </g>"
    )


def _svg_icon_calendar(x: float, y: float, color: str, size: float = 12) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <rect x="1.75" y="2.6" width="8.5" height="7.7" rx="1.4"/>\n'
        '    <path d="M1.75 5.3h8.5M4.2 1.35v2.2M7.8 1.35v2.2"/>\n'
        "  </g>"
    )


def _svg_icon_eye(x: float, y: float, color: str, size: float = 13) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <path d="M1.2 6s1.8-3.3 4.8-3.3S10.8 6 10.8 6 9 9.3 6 9.3 1.2 6 1.2 6Z"/>\n'
        '    <circle cx="6" cy="6" r="1.4"/>\n'
        "  </g>"
    )


def _svg_icon_star(x: float, y: float, color: str, size: float = 13) -> str:
    s = size / 12.0
    return (
        f'  <g transform="translate({x:.1f},{y:.1f}) scale({s:.3f})" '
        f'fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <path d="m6 1.4 1.35 2.75 3.05.45-2.2 2.15.52 3.05L6 8.35 3.28 9.8l.52-3.05-2.2-2.15 3.05-.45L6 1.4Z"/>\n'
        "  </g>"
    )


def _render_repo_icon(
    repo_name: str,
    idx: int,
    x: float,
    y: float,
    icons_dir: Path | None,
    t: dict[str, str],
) -> tuple[str, str]:
    """Return (defs_chunk, svg_chunk) for a 20x20 rounded repository icon."""
    clip_id = f"repoIconClip{idx}"
    defs_chunk = (
        f'    <clipPath id="{clip_id}">'
        f'<rect x="{x:.1f}" y="{y:.1f}" width="20" height="20" rx="4.5"/>'
        f"</clipPath>"
    )

    if icons_dir is not None:
        png_path = icons_dir / f"{repo_name}.png"
        if png_path.exists():
            b64 = base64.b64encode(png_path.read_bytes()).decode("ascii")
            chunk = (
                f'  <rect x="{x:.1f}" y="{y:.1f}" width="20" height="20" rx="4.5" '
                f'fill="{t["tile_bg"]}"/>\n'
                f'  <image x="{x:.1f}" y="{y:.1f}" width="20" height="20" '
                f'preserveAspectRatio="xMidYMid slice" clip-path="url(#{clip_id})" '
                f'href="data:image/png;base64,{b64}"/>\n'
                f'  <rect x="{x + 0.25:.2f}" y="{y + 0.25:.2f}" width="19.5" height="19.5" rx="4.25" '
                f'fill="none" stroke="{t["tile_border"]}" stroke-width="0.6" opacity="0.7"/>'
            )
            return defs_chunk, chunk

    key = repo_name.lower()
    if "mactorrent" in key:
        grad_id = f"iconGrad{idx}"
        defs_chunk += (
            f'\n    <linearGradient id="{grad_id}" x1="0%" y1="0%" x2="100%" y2="100%">'
            '<stop offset="0%" stop-color="#0a84ff"/>'
            '<stop offset="100%" stop-color="#00c7be"/>'
            "</linearGradient>"
        )
        chunk = (
            f'  <rect x="{x:.1f}" y="{y:.1f}" width="20" height="20" rx="4.5" fill="url(#{grad_id})"/>\n'
            f'  <g transform="translate({x + 3.5:.1f},{y + 3.5:.1f})" fill="none" stroke="#ffffff" '
            'stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">\n'
            '    <path d="M6.5 1.5v7.2M3.6 6.1 6.5 9 9.4 6.1"/>\n'
            '    <path d="M2.2 11.4c1.2.8 2.6 1.1 4.3 1.1s3.1-.3 4.3-1.1"/>\n'
            "  </g>"
        )
        return defs_chunk, chunk

    if "frameinterpolation" in key:
        grad_id = f"iconGrad{idx}"
        defs_chunk += (
            f'\n    <linearGradient id="{grad_id}" x1="0%" y1="0%" x2="100%" y2="100%">'
            '<stop offset="0%" stop-color="#6366f1"/>'
            '<stop offset="100%" stop-color="#a855f7"/>'
            "</linearGradient>"
        )
        chunk = (
            f'  <rect x="{x:.1f}" y="{y:.1f}" width="20" height="20" rx="4.5" fill="url(#{grad_id})"/>\n'
            f'  <g transform="translate({x + 3.2:.1f},{y + 3.8:.1f})" fill="none" stroke="#ffffff" '
            'stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">\n'
            '    <rect x="0.8" y="2.2" width="6.2" height="7.8" rx="1.2" opacity="0.45"/>\n'
            '    <rect x="3.7" y="1.2" width="6.2" height="7.8" rx="1.2" opacity="0.72"/>\n'
            '    <rect x="6.6" y="2.2" width="6.2" height="7.8" rx="1.2" fill="#ffffff" fill-opacity="0.22"/>\n'
            "  </g>"
        )
        return defs_chunk, chunk

    chunk = (
        f'  <rect x="{x:.1f}" y="{y:.1f}" width="20" height="20" rx="4.5" '
        f'fill="{t["tile_bg"]}" stroke="{t["tile_border"]}" stroke-width="1"/>\n'
        f'  <g transform="translate({x + 4.0:.1f},{y + 4.0:.1f})" fill="none" stroke="{t["text_muted"]}" '
        'stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">\n'
        '    <path d="M6 1.2 10.5 3.6v4.8L6 10.8 1.5 8.4V3.6L6 1.2Z"/>\n'
        '    <path d="M1.5 3.6 6 6l4.5-2.4M6 6v4.8"/>\n'
        "  </g>"
    )
    return defs_chunk, chunk


def render_overview_svg(
    theme_name: str,
    summary: dict[str, int],
    top_downloads: list[dict[str, Any]],
    updated_at_svg: str,
    repos_with_downloads_count: int,
    top_limit: int = FEATURED_COUNT,
    icons_dir: Path | None = None,
    tracking_since: str = "",
) -> str:
    """Render a single unified, duplicate-free Public Repository Stats SVG card."""
    t = THEMES[theme_name]
    rows = top_downloads[:top_limit]
    max_dl = max((r["release_downloads"] for r in rows), default=1) or 1

    row_pitch = 40
    header_y = 192
    first_row_y = 242
    last_row_y = first_row_y + max(len(rows) - 1, 0) * row_pitch
    footer_y = last_row_y + 39
    height = footer_y + 20

    start = datetime.fromisoformat(tracking_since).strftime("%d %b %Y") if tracking_since else ""
    since = f"SINCE {start.upper()}" if start else "TRACKED"
    tiles = [
        (
            "Release Downloads",
            "ALL-TIME",
            format_int(summary["release_downloads"]),
            f"{format_int(repos_with_downloads_count)} repos with downloads",
            t["accent_green"],
            "download",
        ),
        (
            "Git Clones",
            since,
            format_int(summary["total_clones"]),
            f"{format_int(summary['clones_14d'])} in the last 14 days",
            t["accent_blue"],
            "clones",
        ),
        (
            "Page Views",
            since,
            format_int(summary["total_views"]),
            f"{format_int(summary['views_14d'])} in the last 14 days",
            t["accent_purple"],
            "eye",
        ),
        (
            "Stars",
            "TOTAL",
            format_int(summary["stars"]),
            f"Across {format_int(summary['public_repos'])} public repos",
            t["accent_amber"],
            "star",
        ),
    ]

    tile_chunks: list[str] = []
    for idx, (label, scope_tag, value, caption, accent, icon_kind) in enumerate(tiles):
        tx = 24 + idx * 206
        ty = 62
        if icon_kind == "download":
            icon_svg = _svg_icon_download(tx + 14, ty + 25.5, accent, 12.5)
        elif icon_kind == "clones":
            icon_svg = _svg_icon_clones(tx + 14, ty + 25.5, accent, 12.5)
        elif icon_kind == "eye":
            icon_svg = _svg_icon_eye(tx + 14, ty + 25.5, accent, 12.5)
        else:
            icon_svg = _svg_icon_star(tx + 14, ty + 25.5, accent, 12.5)
        tile_chunks.append(
            f'  <rect x="{tx}" y="{ty}" width="194" height="90" rx="9" '
            f'fill="{t["tile_bg"]}" stroke="{t["tile_border"]}" stroke-width="1"/>\n'
            f'  <rect x="{tx + 14}" y="{ty + 12}" width="22" height="3" rx="1.5" fill="{accent}"/>\n'
            f'  <text x="{tx + 180}" y="{ty + 17}" text-anchor="end" class="scope-tag">{svg_escape(scope_tag)}</text>\n'
            f"{icon_svg}\n"
            f'  <text x="{tx + 31}" y="{ty + 36}" class="tile-label">{svg_escape(label)}</text>\n'
            f'  <text x="{tx + 14}" y="{ty + 63}" class="tile-value" fill="{accent}">{svg_escape(value)}</text>\n'
            f'  <text x="{tx + 14}" y="{ty + 80}" class="tile-sub">{svg_escape(caption)}</text>'
        )

    # Adjacent columns use one comparable period. Never sum daily uniques.
    # The long-term download counter is the sum of public release asset counters.
    columns = [
        (367, "Release downloads", "ALL TIME", "release_downloads", "green", _svg_icon_download, 63),
        (469, "Clones", "14 DAYS", "clones_14d", "cyan", _svg_icon_clones, 30),
        (562, "Unique cloners", "14 DAYS", "unique_cloners_14d", "blue", _svg_icon_person, 50),
        (658, "Releases", "ALL TIME", "releases_count", "purple", _svg_icon_tag, 31),
    ]
    headers = []
    for x, label, window, _, color, icon, offset in columns:
        headers.append(icon(x - offset, header_y - 11, t[f"accent_{color}"], 13))
        headers.append(
            f'  <text x="{x + 9}" y="{header_y}" text-anchor="middle" class="metric">{label}</text>\n'
            f'  <text x="{x}" y="{header_y + 16}" text-anchor="middle" class="col-head">{window}</text>'
        )
    metric_headers = "\n".join(headers)
    icon_defs: list[str] = []
    row_chunks: list[str] = []
    for idx, repo in enumerate(rows):
        ry = first_row_y + idx * row_pitch
        name_label = truncate_text(repo["name"], 26)
        bar_w = bar_width(repo["release_downloads"], max_dl, 64)
        cells = []
        for x, _, _, field, color, _, _ in columns:
            value = repo[field]
            display = format_int(value) if value is not None else "—"
            style = f"col-{color}" if value else "col-zero"
            cells.append(
                f'  <text x="{x}" y="{ry}" text-anchor="middle" class="{style}">{display}</text>'
            )
        latest = format_extended_date(repo.get("latest_release_at"))
        defs, app_icon = _render_repo_icon(repo["name"], idx, 24, ry - 14.5, icons_dir, t)
        icon_defs.append(defs)
        row_chunks.append(f'  <g><title>{svg_escape(repo["name"])}</title>')
        row_chunks.append(app_icon)
        row_chunks.append(f'  <text x="52" y="{ry}" class="repo-name">{svg_escape(name_label)}</text>')
        row_chunks.append(
            f'  <rect x="234" y="{ry - 8.5}" width="64" height="8" rx="4" fill="{t["track_bg"]}"/>'
        )
        if bar_w:
            row_chunks.append(
                f'  <rect x="234" y="{ry - 8.5}" width="{bar_w}" height="8" rx="4" fill="url(#greenGrad)"/>'
            )
        row_chunks.extend(cells)
        row_chunks.append(f'  <text x="836" y="{ry}" text-anchor="end" class="col-date">{svg_escape(latest)}</text>')
        row_chunks.append('  </g>')
        if idx + 1 < len(rows):
            row_chunks.append(
                f'  <line x1="24" y1="{ry+15.5}" x2="836" y2="{ry+15.5}" stroke="{t["divider"]}"/>'
            )

    scope_right = f"{format_int(summary['public_repos'])} tracked public repositories"
    shown_dl = sum(r["release_downloads"] for r in rows)
    footer_left = f"{len(rows)} apps · {format_int(shown_dl)} release downloads · Log scale"
    footer_right = f"Updated {updated_at_svg}"

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="{height}" viewBox="0 0 860 {height}" role="img" aria-label="Public Repository Stats">
  <defs>
    <linearGradient id="greenGrad" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{t['accent_green']}"/>
      <stop offset="100%" stop-color="{t['accent_green_end']}"/>
    </linearGradient>
{chr(10).join(icon_defs)}
    <style>
      .title {{ font: 700 15.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .meta {{ font: 500 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .footnote {{ font: 400 11px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .scope-tag {{ font: 600 9px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.5px; }}
      .tile-label {{ font: 600 13px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .tile-value {{ font: 700 23px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-variant-numeric: tabular-nums; }}
      .tile-sub {{ font: 400 10.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .section-kicker {{ font: 700 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; letter-spacing: 0.6px; }}
      .metric {{ font: 600 11.8px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .col-head {{ font: 700 9.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.45px; }}
      .repo-name {{ font: 600 12.4px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .col-green {{ font: 700 14px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_green']}; font-variant-numeric: tabular-nums; }}
      .col-cyan {{ font: 600 14px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_cyan']}; font-variant-numeric: tabular-nums; }}
      .col-blue {{ font: 600 14px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_blue']}; font-variant-numeric: tabular-nums; }}
      .col-purple {{ font: 600 14px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_purple']}; font-variant-numeric: tabular-nums; }}
      .col-date {{ font: 500 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; font-variant-numeric: tabular-nums; }}
      .col-zero {{ font: 400 12px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; opacity: 0.45; }}
    </style>
  </defs>

  <text x="24" y="33" class="title">Public Repository Stats</text>
  <text x="836" y="33" text-anchor="end" class="meta">{svg_escape(scope_right)}</text>

  <line x1="24" y1="47" x2="836" y2="47" stroke="{t['divider']}" stroke-width="1"/>

{chr(10).join(tile_chunks)}

  <line x1="24" y1="168" x2="836" y2="168" stroke="{t['divider']}" stroke-width="1"/>

  <text x="24" y="{header_y+7}" class="section-kicker">FEATURED APPS</text>
{metric_headers}
{_svg_icon_calendar(742, header_y - 4, t['text_muted'], 13)}
  <text x="836" y="{header_y + 7}" text-anchor="end" class="metric">Latest release</text>
  <line x1="24" y1="{header_y + 26}" x2="836" y2="{header_y + 26}" stroke="{t['divider']}" stroke-width="0.75"/>

{chr(10).join(row_chunks)}

  <text x="24" y="{footer_y}" class="footnote">{svg_escape(footer_left)}</text>
  <text x="836" y="{footer_y}" text-anchor="end" class="footnote">{svg_escape(footer_right)}</text>
</svg>
"""


def render_readme_stats(cache_bust: str) -> str:
    suffix = f"-{cache_bust}" if cache_bust else ""
    return "\n".join(
        [
            "<picture>",
            f'  <source media="(prefers-color-scheme: dark)" srcset="./assets/stats-overview-dark{suffix}.svg">',
            f'  <source media="(prefers-color-scheme: light)" srcset="./assets/stats-overview-light{suffix}.svg">',
            f'  <img alt="Public release downloads, Git clones, page views and stars. Featured apps list clones and unique cloners over 14 days." src="./assets/stats-overview-light{suffix}.svg" width="100%">',
            "</picture>",
        ]
    )


def update_readme_content(content: str, body: str) -> str:
    replacement = f"{STATS_START_MARKER}\n{body}\n{STATS_END_MARKER}"
    pattern = re.compile(
        rf"{re.escape(STATS_START_MARKER)}.*?{re.escape(STATS_END_MARKER)}",
        flags=re.DOTALL,
    )
    if pattern.search(content):
        return pattern.sub(lambda _: replacement, content, count=1)
    if STATS_START_MARKER in content or STATS_END_MARKER in content:
        raise RuntimeError("Incomplete README markers. The profile was not changed.")
    return content.rstrip() + ("\n\n" if content.strip() else "") + replacement + "\n"


def _repo_unique_cloners(info: dict[str, Any]) -> tuple[int, int]:
    """Return (cumulative_unique_cloners, unique_cloners_14d) for a repository entry."""
    totals = info.get("totals") or {}
    last_14d = info.get("last_14d") or {}
    clones_daily = info.get("clones_daily") or {}
    u14 = int(last_14d.get("unique_cloners", 0))
    daily_sum = sum(int(v.get("uniques", 0)) for v in clones_daily.values())
    stored_tot = int(totals.get("unique_cloners", 0))
    return max(stored_tot, daily_sum, u14), u14


def build_ranked_lists(
    repos_data: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    for name, info in repos_data.items():
        totals = info.get("totals") or {}
        last_14d = info.get("last_14d") or {}
        total_unique_cloners, unique_cloners_14d = _repo_unique_cloners(info)
        entries.append(
            {
                "name": name,
                "html_url": info.get("html_url", ""),
                "total_clones": int(totals.get("clones", 0)),
                "clones_14d": int(last_14d.get("clones", 0)),
                "total_unique_cloners": total_unique_cloners,
                "unique_cloners_14d": unique_cloners_14d,
                "total_views": int(totals.get("views", 0)),
                "views_14d": int(last_14d.get("views", 0)),
                "releases_count": int(info.get("releases_count", 0)),
                "release_downloads": int(info.get("release_downloads", 0)),
                "latest_release_at": info.get("latest_release_at"),
                "stars": int(info.get("stars", 0)),
                "forks": int(info.get("forks", 0)),
            }
        )

    by_downloads = sorted(
        entries,
        key=lambda r: (
            -r["release_downloads"],
            -r["releases_count"],
            -r["total_clones"],
            -r["stars"],
            r["name"].lower(),
        ),
    )
    by_clones = sorted(
        entries,
        key=lambda r: (
            -r["total_clones"],
            -r["release_downloads"],
            -r["stars"],
            -r["total_views"],
            -r["forks"],
            r["name"].lower(),
        ),
    )
    by_views = sorted(
        entries,
        key=lambda r: (
            -r["total_views"],
            -r["views_14d"],
            -r["total_clones"],
            -r["stars"],
            r["name"].lower(),
        ),
    )
    return by_downloads, by_clones, by_views


def write_outputs(
    *,
    tracking_since: str,
    updated_at_svg: str,
    updated_at_readme: str,
    summary: dict[str, int],
    repos_data: dict[str, Any],
    history_payload: dict[str, Any],
    data_path: Path,
    readme_path: Path,
    assets_dir: Path,
    dry_run: bool,
    top_limit: int = FEATURED_COUNT,
) -> None:
    by_downloads, _, _ = build_ranked_lists(repos_data)
    dl_nonzero = [r for r in by_downloads if r["release_downloads"] > 0]
    # The overview counts all tracked public projects, including pins. The six
    # app rows must never duplicate the native profile pins or promote a fork.
    eligible = [
        row for row in by_downloads
        if repos_data[row["name"]].get("pinned") is False
        and not repos_data[row["name"]].get("fork")
        and not repos_data[row["name"]].get("archived")
        and row["releases_count"] > 0
    ]
    top_limit = min(FEATURED_COUNT, top_limit)
    top_downloads = eligible[:top_limit]
    if not top_downloads:
        raise RuntimeError("No eligible app rows. Refresh GitHub pins before rendering.")

    icons_dir = assets_dir / "repo-icons"
    dark_svg = render_overview_svg(
        "dark",
        summary,
        top_downloads,
        updated_at_svg,
        repos_with_downloads_count=len(dl_nonzero),
        top_limit=top_limit,
        icons_dir=icons_dir,
        tracking_since=tracking_since,
    )
    light_svg = render_overview_svg(
        "light",
        summary,
        top_downloads,
        updated_at_svg,
        repos_with_downloads_count=len(dl_nonzero),
        top_limit=top_limit,
        icons_dir=icons_dir,
        tracking_since=tracking_since,
    )

    cache_bust = hashlib.sha256(dark_svg.encode("utf-8")).hexdigest()[:8]
    svgs = {
        f"stats-overview-dark-{cache_bust}.svg": dark_svg,
        f"stats-overview-light-{cache_bust}.svg": light_svg,
    }
    existing_readme = readme_path.read_text(encoding="utf-8") if readme_path.exists() else ""
    readme_content = update_readme_content(existing_readme, render_readme_stats(cache_bust))

    if not dry_run:
        data_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.write_text(
            json.dumps(history_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        assets_dir.mkdir(parents=True, exist_ok=True)
        for old_svg in assets_dir.glob("stats-overview-*.svg"):
            if old_svg.name not in svgs:
                old_svg.unlink(missing_ok=True)
        for filename, svg_content in svgs.items():
            (assets_dir / filename).write_text(svg_content, encoding="utf-8", newline="\n")
        readme_path.write_text(readme_content, encoding="utf-8", newline="\n")


def _fetch_single_repo_stats(
    repo: dict[str, Any],
    prev_entry: dict[str, Any],
    token: str,
) -> tuple[str, dict[str, Any], str | None, int, int, list[str]]:
    """Fetch traffic and release metrics for a single public repository."""
    name = repo["name"]
    owner = repo["owner"]["login"]

    clones_daily = prev_entry.get("clones_daily", {})
    views_daily = prev_entry.get("views_daily", {})
    clones_14d = 0
    unique_cloners_14d = 0
    views_14d = 0
    traffic_success = 0
    traffic_forbidden = 0
    earliest_day: str | None = None
    warnings: list[str] = []

    try:
        clones_resp, _ = github_get(
            f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
            f"{urllib.parse.quote(name)}/traffic/clones?per=day",
            token,
        )
        clones_resp = clones_resp or {}
        clones_14d = int(clones_resp.get("count", 0))
        unique_cloners_14d = int(clones_resp.get("uniques", 0))
        clones_daily, clones_earliest = merge_daily_buckets(
            clones_daily, clones_resp.get("clones") or []
        )
        if clones_earliest and (earliest_day is None or clones_earliest < earliest_day):
            earliest_day = clones_earliest
        traffic_success += 1
    except GitHubAPIError as exc:
        if exc.status == 403:
            traffic_forbidden += 1
        else:
            warnings.append(f"Warning: could not fetch clones for {name}: {exc}")

    try:
        views_resp, _ = github_get(
            f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
            f"{urllib.parse.quote(name)}/traffic/views?per=day",
            token,
        )
        views_resp = views_resp or {}
        views_14d = int(views_resp.get("count", 0))
        views_daily, views_earliest = merge_daily_buckets(
            views_daily, views_resp.get("views") or []
        )
        if views_earliest and (earliest_day is None or views_earliest < earliest_day):
            earliest_day = views_earliest
        traffic_success += 1
    except GitHubAPIError as exc:
        if exc.status == 403:
            traffic_forbidden += 1
        else:
            warnings.append(f"Warning: could not fetch views for {name}: {exc}")

    try:
        releases_count, release_downloads, latest_release_at = fetch_release_downloads(
            owner, name, token
        )
    except GitHubAPIError as exc:
        warnings.append(f"Warning: could not fetch releases for {name}: {exc}")
        releases_count = int(prev_entry.get("releases_count", 0))
        release_downloads = int(prev_entry.get("release_downloads", 0))
        latest_release_at = prev_entry.get("latest_release_at")

    total_clones = max(sum(v["count"] for v in clones_daily.values()), clones_14d)
    total_unique_cloners = max(sum(v["uniques"] for v in clones_daily.values()), unique_cloners_14d)
    total_views = max(sum(v["count"] for v in views_daily.values()), views_14d)
    stars = int(repo.get("stargazers_count", 0))
    forks = int(repo.get("forks_count", 0))

    entry = {
        "html_url": repo.get("html_url", f"https://github.com/{owner}/{name}"),
        "language": repo.get("language"),
        "fork": bool(repo.get("fork", False)),
        "archived": bool(repo.get("archived", False)),
        "stars": stars,
        "forks": forks,
        "releases_count": releases_count,
        "release_downloads": release_downloads,
        "latest_release_at": latest_release_at,
        "last_14d": {
            "clones": clones_14d,
            "unique_cloners": unique_cloners_14d,
            "views": views_14d,
        },
        "totals": {
            "clones": total_clones,
            "unique_cloners": total_unique_cloners,
            "views": total_views,
        },
        "clones_daily": clones_daily,
        "views_daily": views_daily,
    }
    return name, entry, earliest_day, traffic_success, traffic_forbidden, warnings


def collect_and_update(
    username: str,
    token: str,
    exclude_repos: set[str],
    data_path: Path,
    readme_path: Path,
    top_limit: int = FEATURED_COUNT,
    dry_run: bool = False,
    assets_dir: Path | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    resolved_assets_dir = assets_dir or (readme_path.resolve().parent / "assets")

    now_utc = datetime.now(timezone.utc)
    updated_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_at_svg, updated_at_readme = format_timestamps(now_utc)
    today_utc = now_utc.strftime("%Y-%m-%d")

    exclude_repos = {name.casefold() for name in exclude_repos} | ALWAYS_EXCLUDED
    pinned = fetch_profile_pins(username, token)
    repos = fetch_public_repos(username, token, exclude_repos)
    if not repos:
        raise RuntimeError(f"No public repositories found for user '{username}'.")

    if progress_cb is not None:
        progress_cb(f"Fetching traffic and release stats for {len(repos)} public repos...")

    history = load_history(data_path)
    existing_repos_data: dict[str, Any] = history.get("repos", {})
    updated_repos_data: dict[str, Any] = {}

    traffic_forbidden_count = 0
    traffic_success_count = 0
    earliest_day: str | None = history.get("tracking_since")

    worker_count = max(1, min(FETCH_WORKERS, len(repos)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        results = list(
            pool.map(
                lambda r: _fetch_single_repo_stats(
                    r, existing_repos_data.get(r["name"], {}), token
                ),
                repos,
            )
        )

    for name, entry, repo_earliest, ok_count, forbidden_count, warnings in results:
        for warn in warnings:
            print(warn, file=sys.stderr)
        entry["pinned"] = f"{username}/{name}".casefold() in pinned
        updated_repos_data[name] = entry
        traffic_success_count += ok_count
        traffic_forbidden_count += forbidden_count
        if repo_earliest and (earliest_day is None or repo_earliest < earliest_day):
            earliest_day = repo_earliest

    if traffic_success_count == 0 and traffic_forbidden_count > 0:
        raise RuntimeError(
            "Traffic API returned HTTP 403 Forbidden for all repositories. "
            "Configure either a GitHub App (STATS_APP_CLIENT_ID + STATS_APP_PRIVATE_KEY) "
            "or a Personal Access Token (TRAFFIC_TOKEN) with repository 'Administration: Read-only' "
            "(or classic 'public_repo') permission across your repositories."
        )

    tracking_since = earliest_day or today_utc
    private_repos_count = fetch_private_repos_count(username, token)
    if private_repos_count is None:
        prev_private = (history.get("summary") or {}).get("private_repos")
        if isinstance(prev_private, int):
            private_repos_count = prev_private

    summary: dict[str, Any] = {
        "public_repos": len(updated_repos_data),
        "total_clones": sum(r["totals"]["clones"] for r in updated_repos_data.values()),
        "clones_14d": sum(r["last_14d"]["clones"] for r in updated_repos_data.values()),
        "total_unique_cloners": sum(r["totals"]["unique_cloners"] for r in updated_repos_data.values()),
        "unique_cloners_14d": sum(r["last_14d"]["unique_cloners"] for r in updated_repos_data.values()),
        "total_views": sum(r["totals"]["views"] for r in updated_repos_data.values()),
        "views_14d": sum(r["last_14d"]["views"] for r in updated_repos_data.values()),
        "release_downloads": sum(r["release_downloads"] for r in updated_repos_data.values()),
        "stars": sum(r["stars"] for r in updated_repos_data.values()),
        "forks": sum(r["forks"] for r in updated_repos_data.values()),
    }
    if isinstance(private_repos_count, int):
        summary["private_repos"] = private_repos_count

    sorted_repos_data = dict(sorted(updated_repos_data.items(), key=lambda kv: kv[0].lower()))
    new_history = {
        "version": 1,
        "username": username,
        "excluded_repos": sorted(exclude_repos),
        "tracking_since": tracking_since,
        "last_updated": updated_at_iso,
        "summary": summary,
        "repos": sorted_repos_data,
    }

    write_outputs(
        tracking_since=tracking_since,
        updated_at_svg=updated_at_svg,
        updated_at_readme=updated_at_readme,
        summary=summary,
        repos_data=sorted_repos_data,
        history_payload=new_history,
        data_path=data_path,
        readme_path=readme_path,
        assets_dir=resolved_assets_dir,
        dry_run=dry_run,
        top_limit=max(1, top_limit),
    )

    return {"summary": summary, "tracking_since": tracking_since, "updated_at": updated_at_readme}


def render_from_history(
    data_path: Path,
    readme_path: Path,
    assets_dir: Path,
    exclude_repos: set[str] | None = None,
    top_limit: int = FEATURED_COUNT,
) -> dict[str, Any]:
    """Re-render SVG cards and README.md directly from existing data/traffic_history.json."""
    history = load_history(data_path)
    raw_repos_data = history.get("repos") or {}
    if not raw_repos_data:
        raise RuntimeError(f"No repository history found in {data_path}.")

    effective_excluded = (
        {r.lower() for r in exclude_repos}
        if exclude_repos is not None
        else {str(r).lower() for r in history.get("excluded_repos", [])}
    )
    repos_data = {
        name: info
        for name, info in raw_repos_data.items()
        if name.casefold() not in (effective_excluded | ALWAYS_EXCLUDED)
        and not info.get("private") and not info.get("disabled")
    }
    history["excluded_repos"] = sorted(effective_excluded)
    history["repos"] = dict(sorted(repos_data.items(), key=lambda kv: kv[0].lower()))

    tracking_since = history.get("tracking_since", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    raw_updated = history.get("last_updated", "")
    dt_utc = parse_iso_utc(raw_updated) if raw_updated else datetime.now(timezone.utc)
    updated_at_svg, updated_at_readme = format_timestamps(dt_utc)

    summary: dict[str, Any] = {
        "public_repos": len(repos_data),
        "total_clones": sum(int((r.get("totals") or {}).get("clones", 0)) for r in repos_data.values()),
        "clones_14d": sum(int((r.get("last_14d") or {}).get("clones", 0)) for r in repos_data.values()),
        "total_unique_cloners": sum(_repo_unique_cloners(r)[0] for r in repos_data.values()),
        "unique_cloners_14d": sum(_repo_unique_cloners(r)[1] for r in repos_data.values()),
        "total_views": sum(int((r.get("totals") or {}).get("views", 0)) for r in repos_data.values()),
        "views_14d": sum(int((r.get("last_14d") or {}).get("views", 0)) for r in repos_data.values()),
        "release_downloads": sum(int(r.get("release_downloads", 0)) for r in repos_data.values()),
        "stars": sum(int(r.get("stars", 0)) for r in repos_data.values()),
        "forks": sum(int(r.get("forks", 0)) for r in repos_data.values()),
    }
    prev_private = (history.get("summary") or {}).get("private_repos")
    if isinstance(prev_private, int):
        summary["private_repos"] = prev_private
    history["summary"] = summary

    write_outputs(
        tracking_since=tracking_since,
        updated_at_svg=updated_at_svg,
        updated_at_readme=updated_at_readme,
        summary=summary,
        repos_data=history["repos"],
        history_payload=history,
        data_path=data_path,
        readme_path=readme_path,
        assets_dir=assets_dir,
        dry_run=False,
        top_limit=max(1, top_limit),
    )
    return {"summary": summary, "tracking_since": tracking_since, "updated_at": updated_at_readme}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Update GitHub public repository statistics.")
    parser.add_argument(
        "--username",
        default=os.environ.get("GITHUB_USERNAME", "tiadiff"),
        help="GitHub username to scan public repositories for (default: tiadiff).",
    )
    parser.add_argument(
        "--exclude",
        default=os.environ.get("EXCLUDE_REPOS", DEFAULT_EXCLUDE_REPOS),
        help=f"Comma-separated repository names to exclude (default: {DEFAULT_EXCLUDE_REPOS}).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=int(os.environ.get("TOP_REPOS_LIMIT", str(FEATURED_COUNT))),
        help="Number of repositories displayed in the SVG card (default: 6).",
    )
    parser.add_argument(
        "--data-file",
        default=os.environ.get("DATA_FILE", "data/traffic_history.json"),
        help="Path to persistent traffic history JSON file.",
    )
    parser.add_argument(
        "--readme",
        default=os.environ.get("README_FILE", "README.md"),
        help="Path to README.md file.",
    )
    parser.add_argument(
        "--assets-dir",
        default=os.environ.get("ASSETS_DIR", "assets"),
        help="Directory for generated SVG cards.",
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="Re-render SVG cards and README.md from existing history JSON without calling the API.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch stats and print summary without modifying files.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    exclude_set = {item.strip().lower() for item in args.exclude.split(",") if item.strip()}

    if args.render_only:
        try:
            result = render_from_history(
                data_path=Path(args.data_file),
                readme_path=Path(args.readme),
                assets_dir=Path(args.assets_dir),
                exclude_repos=exclude_set,
                top_limit=max(1, args.top),
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    else:
        token = (os.environ.get("STATS_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        if not token:
            print(
                "Error: missing API token. Set STATS_TOKEN (preferred) or GITHUB_TOKEN.",
                file=sys.stderr,
            )
            return 1

        try:
            result = collect_and_update(
                username=args.username,
                token=token,
                exclude_repos=exclude_set,
                data_path=Path(args.data_file),
                readme_path=Path(args.readme),
                top_limit=max(1, args.top),
                dry_run=args.dry_run,
                assets_dir=Path(args.assets_dir),
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    s = result["summary"]
    print(
        f"Updated stats for {args.username} ({s['public_repos']} public repos) | "
        f"Clones: {s['total_clones']} (14d: {s['clones_14d']}) | "
        f"Views: {s['total_views']} (14d: {s['views_14d']}) | "
        f"Release downloads: {s['release_downloads']} | "
        f"Stars: {s['stars']} | Forks: {s['forks']} | "
        f"Tracked since: {result['tracking_since']} | "
        f"Updated: {result['updated_at']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
