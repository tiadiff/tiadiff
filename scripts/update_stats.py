#!/usr/bin/env python3
"""Collect GitHub public repository traffic and engagement stats, render
theme-aware SVG cards, and update README.md.

Uses only the Python standard library so automation runs with zero external
dependencies. Daily clone and view counts from GitHub's 14-day Traffic API are
merged monotonically into data/traffic_history.json to build cumulative totals.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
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

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "card_bg": "#0d1117",
        "card_border": "#30363d",
        "tile_bg": "#161b22",
        "tile_border": "#262c36",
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
        "accent_amber": "#d29922",
        "accent_purple": "#bc8cff",
        "accent_purple_end": "#8957e5",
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
        "accent_amber": "#9a6700",
        "accent_purple": "#8250df",
        "accent_purple_end": "#a475f9",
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


def github_get(url: str, token: str) -> tuple[Any, dict[str, str]]:
    """Perform an authenticated GET request against the GitHub REST API."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {token}",
    }

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers, method="GET")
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


def fetch_public_repos(username: str, token: str, exclude_repos: set[str]) -> list[dict[str, Any]]:
    """Return all active public repositories owned by username, minus exclusions."""
    query = urllib.parse.urlencode({"type": "owner", "per_page": 100, "sort": "full_name"})
    url = f"{API_BASE}/users/{urllib.parse.quote(username)}/repos?{query}"
    raw_repos = github_get_paginated(url, token)

    public_repos: list[dict[str, Any]] = []
    for repo in raw_repos:
        if repo.get("private", False) or repo.get("disabled", False):
            continue
        owner_login = (repo.get("owner") or {}).get("login", "")
        if owner_login.lower() != username.lower():
            continue
        name = repo.get("name", "")
        if not name or name.lower() in exclude_repos:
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


def fetch_release_downloads(owner: str, repo_name: str, token: str) -> tuple[int, int]:
    """Return (releases_count, total_asset_downloads) for a repository."""
    url = (
        f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
        f"{urllib.parse.quote(repo_name)}/releases?per_page=100"
    )
    releases = github_get_paginated(url, token)
    downloads = 0
    for release in releases:
        for asset in release.get("assets") or []:
            downloads += int(asset.get("download_count", 0))
    return len(releases), downloads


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
    """Return (short_utc_for_svg, full_utc_and_italian_rome_time_for_readme)."""
    short_utc = dt_utc.strftime("%Y-%m-%d %H:%M UTC")
    rome_dt, gmt_label = to_europe_rome(dt_utc)
    italian_local = (
        f"{rome_dt.day} {ITALIAN_MONTHS[rome_dt.month]} {rome_dt.year} "
        f"ore {rome_dt:%H:%M} {gmt_label}"
    )
    return short_utc, f"{short_utc} - {italian_local}"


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


def render_overview_svg(
    theme_name: str,
    summary: dict[str, int],
    top_cloned: list[dict[str, Any]],
    tracking_since: str,
    updated_at: str,
    top_limit: int = 10,
) -> str:
    """Render the top Public Repository Activity SVG dashboard card."""
    t = THEMES[theme_name]
    rows = top_cloned[:top_limit]
    max_clones = max((r["total_clones"] for r in rows), default=1) or 1
    row_pitch = 31
    first_row_y = 274
    footer_y = first_row_y + max(len(rows) - 1, 0) * row_pitch + 32
    height = footer_y + 20

    tiles = [
        (
            "Git Clones",
            "CUMULATIVE",
            format_int(summary["total_clones"]),
            f"{format_int(summary['clones_14d'])} in the last 14 days",
            t["accent_blue"],
        ),
        (
            "Release Downloads",
            "ALL-TIME",
            format_int(summary["release_downloads"]),
            "Published release binaries",
            t["accent_green"],
        ),
        (
            "Stars",
            "ALL-TIME",
            format_int(summary["stars"]),
            "Repository bookmarks",
            t["accent_amber"],
        ),
        (
            "Forks",
            "ALL-TIME",
            format_int(summary["forks"]),
            "Community copies",
            t["accent_purple"],
        ),
    ]

    tile_chunks: list[str] = []
    for idx, (label, scope_tag, value, caption, accent) in enumerate(tiles):
        tx = 28 + idx * 204
        ty = 90
        tile_chunks.append(
            f'  <rect x="{tx}" y="{ty}" width="192" height="106" rx="10" '
            f'fill="{t["tile_bg"]}" stroke="{t["tile_border"]}" stroke-width="1"/>\n'
            f'  <rect x="{tx + 16}" y="{ty + 14}" width="24" height="3" rx="1.5" fill="{accent}"/>\n'
            f'  <text x="{tx + 176}" y="{ty + 19}" text-anchor="end" class="scope-tag">{svg_escape(scope_tag)}</text>\n'
            f'  <text x="{tx + 16}" y="{ty + 39}" class="tile-label">{svg_escape(label)}</text>\n'
            f'  <text x="{tx + 16}" y="{ty + 72}" class="tile-value" fill="{accent}">{svg_escape(value)}</text>\n'
            f'  <text x="{tx + 16}" y="{ty + 93}" class="tile-sub">{svg_escape(caption)}</text>'
        )

    bar_chunks: list[str] = []
    for idx, repo in enumerate(rows):
        ry = first_row_y + idx * row_pitch
        name_label = truncate_text(repo["name"], 26)
        ratio = repo["total_clones"] / max_clones if max_clones > 0 else 0.0
        bar_w = max(8, round(240 * ratio)) if repo["total_clones"] > 0 else 0

        total_str = format_int(repo["total_clones"])
        recent_str = format_int(repo["clones_14d"])
        dl_str = format_int(repo["release_downloads"]) if repo["release_downloads"] > 0 else "—"
        dl_cls = "col-green" if repo["release_downloads"] > 0 else "col-zero"
        stars_str = format_int(repo["stars"]) if repo["stars"] > 0 else "—"
        stars_cls = "col-amber" if repo["stars"] > 0 else "col-zero"

        divider = (
            f'  <line x1="28" y1="{ry + 12}" x2="832" y2="{ry + 12}" stroke="{t["divider"]}" stroke-width="0.75"/>\n'
            if idx < len(rows) - 1
            else ""
        )
        bar_fill = (
            f'  <rect x="268" y="{ry - 9}" width="{bar_w}" height="9" rx="4.5" fill="url(#blueGrad)"/>\n'
            if bar_w > 0
            else ""
        )
        bar_chunks.append(
            f'  <text x="28" y="{ry}" class="repo-name">{svg_escape(name_label)}</text>\n'
            f'  <rect x="268" y="{ry - 9}" width="240" height="9" rx="4.5" fill="{t["track_bg"]}"/>\n'
            f"{bar_fill}"
            f'  <text x="584" y="{ry}" text-anchor="end" class="col-primary">{svg_escape(total_str)}</text>\n'
            f'  <text x="652" y="{ry}" text-anchor="end" class="col-muted">{svg_escape(recent_str)}</text>\n'
            f'  <text x="752" y="{ry}" text-anchor="end" class="{dl_cls}">{svg_escape(dl_str)}</text>\n'
            f'  <text x="832" y="{ry}" text-anchor="end" class="{stars_cls}">{svg_escape(stars_str)}</text>\n'
            f"{divider}".rstrip("\n")
        )

    private_count = summary.get("private_repos")
    if isinstance(private_count, int):
        subtitle = (
            f"Statistics refer to public repositories only, not private ones "
            f"({format_int(private_count)} private)"
        )
    else:
        subtitle = "Statistics refer to public repositories only, not private ones"

    footer_note = (
        f"Total clones archived daily since {tracking_since} vs rolling 14-day window · "
        "Downloads & stars are all-time GitHub totals"
    )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="{height}" viewBox="0 0 860 {height}" role="img" aria-label="Public Repository Activity">
  <defs>
    <linearGradient id="blueGrad" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{t['accent_blue']}"/>
      <stop offset="100%" stop-color="{t['accent_blue_end']}"/>
    </linearGradient>
    <style>
      .title {{ font: 700 18px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .subtitle {{ font: 500 14px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .footnote {{ font: 400 13.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .pill-text {{ font: 500 13px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; fill: {t['text_muted']}; }}
      .scope-tag {{ font: 600 9.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.6px; }}
      .tile-label {{ font: 600 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .tile-value {{ font: 700 26px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-variant-numeric: tabular-nums; }}
      .tile-sub {{ font: 400 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .section-kicker {{ font: 700 11px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.7px; }}
      .col-head {{ font: 700 10px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.6px; }}
      .repo-name {{ font: 600 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .col-primary {{ font: 700 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; font-variant-numeric: tabular-nums; }}
      .col-muted {{ font: 500 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; font-variant-numeric: tabular-nums; }}
      .col-green {{ font: 600 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_green']}; font-variant-numeric: tabular-nums; }}
      .col-amber {{ font: 600 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_amber']}; font-variant-numeric: tabular-nums; }}
      .col-zero {{ font: 400 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; opacity: 0.55; }}
    </style>
  </defs>
  <rect x="0.5" y="0.5" width="859" height="{height - 1}" rx="12" fill="{t['card_bg']}" stroke="{t['card_border']}" stroke-width="1"/>

  <text x="28" y="34" class="title">Public Repository Activity</text>
  <text x="28" y="61" class="subtitle">{svg_escape(subtitle)}</text>

  <rect x="574" y="14" width="258" height="30" rx="15" fill="{t['pill_bg']}" stroke="{t['pill_border']}" stroke-width="1"/>
  <text x="703" y="34" text-anchor="middle" class="pill-text">{svg_escape('Updated ' + updated_at)}</text>

  <line x1="28" y1="76" x2="832" y2="76" stroke="{t['divider']}" stroke-width="1"/>

{chr(10).join(tile_chunks)}

  <line x1="28" y1="214" x2="832" y2="214" stroke="{t['divider']}" stroke-width="1"/>

  <text x="28" y="240" class="section-kicker">MOST CLONED PUBLIC REPOSITORIES</text>
  <text x="584" y="240" text-anchor="end" class="col-head">TOTAL</text>
  <text x="652" y="240" text-anchor="end" class="col-head">14 DAYS</text>
  <text x="752" y="240" text-anchor="end" class="col-head">DOWNLOADS</text>
  <text x="832" y="240" text-anchor="end" class="col-head">STARS</text>
  <line x1="28" y1="250" x2="832" y2="250" stroke="{t['divider']}" stroke-width="0.75"/>

{chr(10).join(bar_chunks)}

  <text x="28" y="{footer_y}" class="footnote">{svg_escape(footer_note)}</text>
</svg>
"""


def render_views_svg(
    theme_name: str,
    summary: dict[str, int],
    top_viewed: list[dict[str, Any]],
    tracking_since: str,
    visited_repos_count: int,
    top_limit: int = 10,
) -> str:
    """Render the dedicated Repository Page Views SVG card."""
    t = THEMES[theme_name]
    rows = top_viewed[:top_limit]
    max_views = max((r["total_views"] for r in rows), default=1) or 1
    row_pitch = 30
    first_row_y = 74
    footer_y = first_row_y + max(len(rows) - 1, 0) * row_pitch + 30
    height = max(324, footer_y + 20)

    bar_chunks: list[str] = []
    for idx, repo in enumerate(rows):
        ry = first_row_y + idx * row_pitch
        name_label = truncate_text(repo["name"], 26)
        ratio = repo["total_views"] / max_views if max_views > 0 else 0.0
        bar_w = max(8, round(170 * ratio)) if repo["total_views"] > 0 else 0

        total_str = format_int(repo["total_views"])
        recent_str = format_int(repo["views_14d"])

        divider = (
            f'  <line x1="312" y1="{ry + 12}" x2="832" y2="{ry + 12}" stroke="{t["divider"]}" stroke-width="0.75"/>\n'
            if idx < len(rows) - 1
            else ""
        )
        bar_fill = (
            f'  <rect x="518" y="{ry - 9}" width="{bar_w}" height="9" rx="4.5" fill="url(#purpleGrad)"/>\n'
            if bar_w > 0
            else ""
        )
        bar_chunks.append(
            f'  <text x="312" y="{ry}" class="repo-name">{svg_escape(name_label)}</text>\n'
            f'  <rect x="518" y="{ry - 9}" width="170" height="9" rx="4.5" fill="{t["track_bg"]}"/>\n'
            f"{bar_fill}"
            f'  <text x="758" y="{ry}" text-anchor="end" class="col-primary">{svg_escape(total_str)}</text>\n'
            f'  <text x="832" y="{ry}" text-anchor="end" class="col-muted">{svg_escape(recent_str)}</text>\n'
            f"{divider}".rstrip("\n")
        )

    footer_note = f"Cumulative views archived daily since {tracking_since} vs rolling 14-day window"
    visited_sub = f"of {summary['public_repos']} active public repos"

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="{height}" viewBox="0 0 860 {height}" role="img" aria-label="Repository Page Views">
  <defs>
    <linearGradient id="purpleGrad" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{t['accent_purple']}"/>
      <stop offset="100%" stop-color="{t['accent_purple_end']}"/>
    </linearGradient>
    <style>
      .title {{ font: 700 16.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .subtitle {{ font: 500 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .footnote {{ font: 400 13.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .scope-tag {{ font: 600 9.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.6px; }}
      .tile-label {{ font: 600 12px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .tile-sub {{ font: 400 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .tile-value-accent {{ font: 700 24px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_purple']}; font-variant-numeric: tabular-nums; }}
      .tile-value {{ font: 700 22px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; font-variant-numeric: tabular-nums; }}
      .section-kicker {{ font: 700 11px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.7px; }}
      .col-head {{ font: 700 10px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.6px; }}
      .repo-name {{ font: 600 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .col-primary {{ font: 700 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; font-variant-numeric: tabular-nums; }}
      .col-muted {{ font: 500 12.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; font-variant-numeric: tabular-nums; }}
    </style>
  </defs>
  <rect x="0.5" y="0.5" width="859" height="{height - 1}" rx="12" fill="{t['card_bg']}" stroke="{t['card_border']}" stroke-width="1"/>

  <text x="28" y="34" class="title">Repository Page Views</text>
  <text x="28" y="52" class="subtitle">Browser visits to public repo pages</text>

  <rect x="28" y="68" width="236" height="84" rx="10" fill="{t['tile_bg']}" stroke="{t['tile_border']}" stroke-width="1"/>
  <rect x="44" y="80" width="24" height="3" rx="1.5" fill="{t['accent_purple']}"/>
  <text x="248" y="85" text-anchor="end" class="scope-tag">SINCE {svg_escape(tracking_since)}</text>
  <text x="44" y="102" class="tile-label">Total Page Views</text>
  <text x="44" y="134" class="tile-value-accent">{svg_escape(format_int(summary['total_views']))}</text>

  <rect x="28" y="164" width="236" height="84" rx="10" fill="{t['tile_bg']}" stroke="{t['tile_border']}" stroke-width="1"/>
  <rect x="44" y="176" width="24" height="3" rx="1.5" fill="{t['text_muted']}" opacity="0.45"/>
  <text x="248" y="181" text-anchor="end" class="scope-tag">ROLLING</text>
  <text x="44" y="198" class="tile-label">Last 14 Days</text>
  <text x="44" y="230" class="tile-value">{svg_escape(format_int(summary['views_14d']))}</text>

  <rect x="28" y="260" width="236" height="94" rx="10" fill="{t['tile_bg']}" stroke="{t['tile_border']}" stroke-width="1"/>
  <rect x="44" y="272" width="24" height="3" rx="1.5" fill="{t['accent_blue']}"/>
  <text x="248" y="277" text-anchor="end" class="scope-tag">REACH</text>
  <text x="44" y="294" class="tile-label">Visited Repositories</text>
  <text x="44" y="324" class="tile-value">{svg_escape(format_int(visited_repos_count))}</text>
  <text x="44" y="342" class="tile-sub">{svg_escape(visited_sub)}</text>

  <line x1="288" y1="24" x2="288" y2="{height - 22}" stroke="{t['divider']}" stroke-width="1"/>

  <text x="312" y="34" class="section-kicker">MOST VISITED PUBLIC REPOSITORIES</text>
  <text x="758" y="34" text-anchor="end" class="col-head">TOTAL</text>
  <text x="832" y="34" text-anchor="end" class="col-head">14 DAYS</text>
  <line x1="312" y1="46" x2="832" y2="46" stroke="{t['divider']}" stroke-width="0.75"/>

{chr(10).join(bar_chunks)}

  <text x="312" y="{footer_y}" class="footnote">{svg_escape(footer_note)}</text>
</svg>
"""


def render_readme_stats(updated_at: str) -> str:
    return "\n".join(
        [
            "<picture>",
            '  <source media="(prefers-color-scheme: dark)" srcset="./assets/stats-overview-dark.svg">',
            '  <source media="(prefers-color-scheme: light)" srcset="./assets/stats-overview-light.svg">',
            '  <img alt="Public Repository Activity" src="./assets/stats-overview-light.svg" width="100%">',
            "</picture>",
            "",
            "<picture>",
            '  <source media="(prefers-color-scheme: dark)" srcset="./assets/stats-views-dark.svg">',
            '  <source media="(prefers-color-scheme: light)" srcset="./assets/stats-views-light.svg">',
            '  <img alt="Repository Page Views" src="./assets/stats-views-light.svg" width="100%">',
            "</picture>",
            "",
            f"<sub>Last updated: **{updated_at}**</sub>",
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
    return f"{replacement}\n"


def build_ranked_lists(repos_data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    for name, info in repos_data.items():
        totals = info.get("totals") or {}
        last_14d = info.get("last_14d") or {}
        entries.append(
            {
                "name": name,
                "html_url": info.get("html_url", ""),
                "total_clones": int(totals.get("clones", 0)),
                "clones_14d": int(last_14d.get("clones", 0)),
                "total_views": int(totals.get("views", 0)),
                "views_14d": int(last_14d.get("views", 0)),
                "release_downloads": int(info.get("release_downloads", 0)),
                "stars": int(info.get("stars", 0)),
                "forks": int(info.get("forks", 0)),
            }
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
    return by_clones, by_views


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
    top_limit: int = 10,
) -> None:
    by_clones, by_views = build_ranked_lists(repos_data)
    viewed_nonzero = [r for r in by_views if r["total_views"] > 0]
    top_viewed = viewed_nonzero[:top_limit] or by_views[:top_limit]

    existing_readme = readme_path.read_text(encoding="utf-8") if readme_path.exists() else ""
    readme_content = update_readme_content(existing_readme, render_readme_stats(updated_at_readme))

    svgs = {
        "stats-overview-dark.svg": render_overview_svg(
            "dark", summary, by_clones, tracking_since, updated_at_svg, top_limit=top_limit
        ),
        "stats-overview-light.svg": render_overview_svg(
            "light", summary, by_clones, tracking_since, updated_at_svg, top_limit=top_limit
        ),
        "stats-views-dark.svg": render_views_svg(
            "dark",
            summary,
            top_viewed,
            tracking_since,
            visited_repos_count=len(viewed_nonzero),
            top_limit=top_limit,
        ),
        "stats-views-light.svg": render_views_svg(
            "light",
            summary,
            top_viewed,
            tracking_since,
            visited_repos_count=len(viewed_nonzero),
            top_limit=top_limit,
        ),
    }

    if not dry_run:
        data_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.write_text(
            json.dumps(history_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        assets_dir.mkdir(parents=True, exist_ok=True)
        for filename, svg_content in svgs.items():
            (assets_dir / filename).write_text(svg_content, encoding="utf-8", newline="\n")
        readme_path.write_text(readme_content, encoding="utf-8", newline="\n")


def collect_and_update(
    username: str,
    token: str,
    exclude_repos: set[str],
    data_path: Path,
    readme_path: Path,
    top_limit: int = 10,
    dry_run: bool = False,
    assets_dir: Path | None = None,
) -> dict[str, Any]:
    resolved_assets_dir = assets_dir or (readme_path.resolve().parent / "assets")

    now_utc = datetime.now(timezone.utc)
    updated_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_at_svg, updated_at_readme = format_timestamps(now_utc)
    today_utc = now_utc.strftime("%Y-%m-%d")

    repos = fetch_public_repos(username, token, exclude_repos)
    if not repos:
        raise RuntimeError(f"No public repositories found for user '{username}'.")

    history = load_history(data_path)
    existing_repos_data: dict[str, Any] = history.get("repos", {})
    updated_repos_data: dict[str, Any] = {}

    traffic_forbidden_count = 0
    traffic_success_count = 0
    earliest_day: str | None = history.get("tracking_since")

    for repo in repos:
        name = repo["name"]
        owner = repo["owner"]["login"]
        prev_entry = existing_repos_data.get(name, {})

        clones_daily = prev_entry.get("clones_daily", {})
        views_daily = prev_entry.get("views_daily", {})
        clones_14d = 0
        views_14d = 0

        try:
            clones_resp, _ = github_get(
                f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
                f"{urllib.parse.quote(name)}/traffic/clones?per=day",
                token,
            )
            clones_resp = clones_resp or {}
            clones_14d = int(clones_resp.get("count", 0))
            clones_daily, clones_earliest = merge_daily_buckets(
                clones_daily, clones_resp.get("clones") or []
            )
            if clones_earliest and (earliest_day is None or clones_earliest < earliest_day):
                earliest_day = clones_earliest
            traffic_success_count += 1
        except GitHubAPIError as exc:
            if exc.status == 403:
                traffic_forbidden_count += 1
            else:
                print(f"Warning: could not fetch clones for {name}: {exc}", file=sys.stderr)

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
            traffic_success_count += 1
        except GitHubAPIError as exc:
            if exc.status == 403:
                traffic_forbidden_count += 1
            else:
                print(f"Warning: could not fetch views for {name}: {exc}", file=sys.stderr)

        try:
            releases_count, release_downloads = fetch_release_downloads(owner, name, token)
        except GitHubAPIError as exc:
            print(f"Warning: could not fetch releases for {name}: {exc}", file=sys.stderr)
            releases_count = int(prev_entry.get("releases_count", 0))
            release_downloads = int(prev_entry.get("release_downloads", 0))

        total_clones = max(sum(v["count"] for v in clones_daily.values()), clones_14d)
        total_views = max(sum(v["count"] for v in views_daily.values()), views_14d)
        stars = int(repo.get("stargazers_count", 0))
        forks = int(repo.get("forks_count", 0))

        updated_repos_data[name] = {
            "html_url": repo.get("html_url", f"https://github.com/{owner}/{name}"),
            "language": repo.get("language"),
            "fork": bool(repo.get("fork", False)),
            "archived": bool(repo.get("archived", False)),
            "stars": stars,
            "forks": forks,
            "releases_count": releases_count,
            "release_downloads": release_downloads,
            "last_14d": {
                "clones": clones_14d,
                "views": views_14d,
            },
            "totals": {
                "clones": total_clones,
                "views": total_views,
            },
            "clones_daily": clones_daily,
            "views_daily": views_daily,
        }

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
    top_limit: int = 10,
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
        if name.lower() not in effective_excluded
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
        default=int(os.environ.get("TOP_REPOS_LIMIT", "10")),
        help="Number of repositories displayed in each SVG card (default: 10).",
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
