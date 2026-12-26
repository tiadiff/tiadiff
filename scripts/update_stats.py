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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "github-profile-public-stats"

TOP_START_MARKER = "<!-- STATS:TOP:START -->"
TOP_END_MARKER = "<!-- STATS:TOP:END -->"
VIEWS_START_MARKER = "<!-- STATS:VIEWS:START -->"
VIEWS_END_MARKER = "<!-- STATS:VIEWS:END -->"

MAX_RETRIES = 3
REQUEST_TIMEOUT = 30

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
) -> str:
    """Render the top Public Repository Activity SVG dashboard card."""
    t = THEMES[theme_name]
    rows = top_cloned[:5]
    max_clones = max((r["total_clones"] for r in rows), default=1) or 1
    height = 246 + max(len(rows), 1) * 28 + 14

    tiles = [
        (
            "Git Clones",
            format_int(summary["total_clones"]),
            f"{format_int(summary['clones_14d'])} in the last 14 days",
            t["accent_blue"],
        ),
        (
            "Release Downloads",
            format_int(summary["release_downloads"]),
            "All-time release binaries",
            t["accent_green"],
        ),
        (
            "Stars",
            format_int(summary["stars"]),
            "All-time repo bookmarks",
            t["accent_amber"],
        ),
        (
            "Forks",
            format_int(summary["forks"]),
            "All-time community copies",
            t["accent_purple"],
        ),
    ]

    tile_chunks: list[str] = []
    for idx, (label, value, caption, accent) in enumerate(tiles):
        tx = 28 + idx * 204
        ty = 84
        tile_chunks.append(
            f'  <rect x="{tx}" y="{ty}" width="192" height="100" rx="10" '
            f'fill="{t["tile_bg"]}" stroke="{t["tile_border"]}" stroke-width="1"/>\n'
            f'  <rect x="{tx + 16}" y="{ty + 14}" width="26" height="3" rx="1.5" fill="{accent}"/>\n'
            f'  <text x="{tx + 16}" y="{ty + 35}" class="tile-label">{svg_escape(label)}</text>\n'
            f'  <text x="{tx + 16}" y="{ty + 67}" class="tile-value" fill="{accent}">{svg_escape(value)}</text>\n'
            f'  <text x="{tx + 16}" y="{ty + 86}" class="tile-sub">{svg_escape(caption)}</text>'
        )

    bar_chunks: list[str] = []
    for idx, repo in enumerate(rows):
        ry = 252 + idx * 28
        name_label = truncate_text(repo["name"], 29)
        ratio = repo["total_clones"] / max_clones if max_clones > 0 else 0.0
        bar_w = max(8, round(332 * ratio)) if repo["total_clones"] > 0 else 0
        dl = repo["release_downloads"]
        if dl > 0:
            right_text = (
                f"{format_count(repo['total_clones'], 'clone', 'clones')} · "
                f"{format_count(dl, 'download', 'downloads')}"
            )
        else:
            right_text = format_count(repo["total_clones"], "clone", "clones")

        bar_fill = (
            f'  <rect x="276" y="{ry - 10}" width="{bar_w}" height="9" rx="4.5" fill="url(#blueGrad)"/>\n'
            if bar_w > 0
            else ""
        )
        bar_chunks.append(
            f'  <text x="28" y="{ry}" class="repo-name">{svg_escape(name_label)}</text>\n'
            f'  <rect x="276" y="{ry - 10}" width="332" height="9" rx="4.5" fill="{t["track_bg"]}"/>\n'
            f"{bar_fill}"
            f'  <text x="832" y="{ry}" text-anchor="end" class="repo-stat">{svg_escape(right_text)}</text>'
        )

    subtitle = (
        f"{summary['public_repos']} active public repos · "
        f"Clones accumulated since {tracking_since} · "
        "Downloads, stars & forks all-time"
    )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="{height}" viewBox="0 0 860 {height}" role="img" aria-label="Public Repository Activity">
  <defs>
    <linearGradient id="blueGrad" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{t['accent_blue']}"/>
      <stop offset="100%" stop-color="{t['accent_blue_end']}"/>
    </linearGradient>
    <style>
      .title {{ font: 700 16px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .subtitle {{ font: 400 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .pill-text {{ font: 500 10.5px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; fill: {t['text_muted']}; }}
      .tile-label {{ font: 600 12px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
      .tile-value {{ font: 700 26px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }}
      .tile-sub {{ font: 400 10.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .section-kicker {{ font: 700 10.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.7px; }}
      .repo-name {{ font: 600 12px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .repo-stat {{ font: 500 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
    </style>
  </defs>
  <rect x="0.5" y="0.5" width="859" height="{height - 1}" rx="12" fill="{t['card_bg']}" stroke="{t['card_border']}" stroke-width="1"/>

  <text x="28" y="34" class="title">Public Repository Activity</text>
  <text x="28" y="54" class="subtitle">{svg_escape(subtitle)}</text>

  <rect x="616" y="18" width="216" height="26" rx="13" fill="{t['pill_bg']}" stroke="{t['pill_border']}" stroke-width="1"/>
  <text x="724" y="35" text-anchor="middle" class="pill-text">{svg_escape('Updated ' + updated_at)}</text>

  <line x1="28" y1="68" x2="832" y2="68" stroke="{t['divider']}" stroke-width="1"/>

{chr(10).join(tile_chunks)}

  <line x1="28" y1="202" x2="832" y2="202" stroke="{t['divider']}" stroke-width="1"/>
  <text x="28" y="226" class="section-kicker">MOST CLONED PUBLIC REPOSITORIES</text>
  <text x="832" y="226" text-anchor="end" class="subtitle">Cumulative clones since {svg_escape(tracking_since)}</text>

{chr(10).join(bar_chunks)}
</svg>
"""


def render_views_svg(
    theme_name: str,
    summary: dict[str, int],
    top_viewed: list[dict[str, Any]],
    tracking_since: str,
) -> str:
    """Render the dedicated Repository Page Views SVG card."""
    t = THEMES[theme_name]
    rows = top_viewed[:5]
    max_views = max((r["total_views"] for r in rows), default=1) or 1
    height = 224

    bar_chunks: list[str] = []
    for idx, repo in enumerate(rows):
        ry = 68 + idx * 30
        name_label = truncate_text(repo["name"], 26)
        ratio = repo["total_views"] / max_views if max_views > 0 else 0.0
        bar_w = max(8, round(212 * ratio)) if repo["total_views"] > 0 else 0
        view_word = "view" if repo["total_views"] == 1 else "views"
        right_text = f"{format_int(repo['total_views'])} {view_word}"

        bar_fill = (
            f'  <rect x="524" y="{ry - 9}" width="{bar_w}" height="9" rx="4.5" fill="url(#purpleGrad)"/>\n'
            if bar_w > 0
            else ""
        )
        bar_chunks.append(
            f'  <text x="308" y="{ry}" class="repo-name">{svg_escape(name_label)}</text>\n'
            f'  <rect x="524" y="{ry - 9}" width="212" height="9" rx="4.5" fill="{t["track_bg"]}"/>\n'
            f"{bar_fill}"
            f'  <text x="832" y="{ry}" text-anchor="end" class="repo-stat">{svg_escape(right_text)}</text>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="{height}" viewBox="0 0 860 {height}" role="img" aria-label="Repository Page Views">
  <defs>
    <linearGradient id="purpleGrad" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{t['accent_purple']}"/>
      <stop offset="100%" stop-color="{t['accent_purple_end']}"/>
    </linearGradient>
    <style>
      .title {{ font: 700 15px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .subtitle {{ font: 400 11px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .tile-label {{ font: 600 11px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; }}
      .tile-value-accent {{ font: 700 24px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['accent_purple']}; }}
      .tile-value {{ font: 700 22px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .section-kicker {{ font: 700 10.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_muted']}; letter-spacing: 0.7px; }}
      .repo-name {{ font: 600 12px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_primary']}; }}
      .repo-stat {{ font: 500 11.5px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: {t['text_secondary']}; }}
    </style>
  </defs>
  <rect x="0.5" y="0.5" width="859" height="{height - 1}" rx="12" fill="{t['card_bg']}" stroke="{t['card_border']}" stroke-width="1"/>

  <text x="28" y="34" class="title">Repository Page Views</text>
  <text x="28" y="52" class="subtitle">Browser visits to public repo pages</text>

  <rect x="28" y="68" width="232" height="62" rx="10" fill="{t['tile_bg']}" stroke="{t['tile_border']}" stroke-width="1"/>
  <text x="44" y="88" class="tile-label">Total Views (since {svg_escape(tracking_since)})</text>
  <text x="44" y="118" class="tile-value-accent">{svg_escape(format_int(summary['total_views']))}</text>

  <rect x="28" y="142" width="232" height="60" rx="10" fill="{t['tile_bg']}" stroke="{t['tile_border']}" stroke-width="1"/>
  <text x="44" y="162" class="tile-label">Views in the Last 14 Days</text>
  <text x="44" y="190" class="tile-value">{svg_escape(format_int(summary['views_14d']))}</text>

  <line x1="284" y1="24" x2="284" y2="200" stroke="{t['divider']}" stroke-width="1"/>

  <text x="308" y="34" class="section-kicker">MOST VISITED PUBLIC REPOSITORIES</text>
{chr(10).join(bar_chunks)}
</svg>
"""


def render_top_section(
    summary: dict[str, int],
    top_cloned: list[dict[str, Any]],
    tracking_since: str,
    updated_at: str,
) -> str:
    quick_links = " · ".join(
        f"[{r['name']}]({r['html_url']}) (`{format_int(r['total_clones'])}`)"
        for r in top_cloned[:5]
    )

    lines = [
        "## Public Activity",
        "",
        (
            f"Aggregated across **{summary['public_repos']} active public repositories** "
            "(excluding this profile repo). **Git Clones** count total `git clone` operations "
            f"archived daily since **{tracking_since}** (to go beyond GitHub's 14-day traffic window), "
            "while **Release Downloads**, **Stars**, and **Forks** reflect all-time totals."
        ),
        "",
        "<picture>",
        '  <source media="(prefers-color-scheme: dark)" srcset="./assets/stats-overview-dark.svg">',
        '  <source media="(prefers-color-scheme: light)" srcset="./assets/stats-overview-light.svg">',
        '  <img alt="Public Repository Activity" src="./assets/stats-overview-light.svg" width="100%">',
        "</picture>",
        "",
        f"**Most cloned:** {quick_links}",
        "",
        f"<sub>Last updated: **{updated_at}** · Page views are tracked separately at the bottom of this profile.</sub>",
    ]
    return "\n".join(lines)


def _format_repo_bullet(repo: dict[str, Any]) -> str:
    parts: list[str] = []
    if repo["total_clones"] > 0:
        clone_str = format_count(repo["total_clones"], "clone", "clones")
        if repo["clones_14d"] != repo["total_clones"]:
            parts.append(f"{clone_str} ({format_int(repo['clones_14d'])} in 14d)")
        else:
            parts.append(clone_str)
    if repo["release_downloads"] > 0:
        parts.append(format_count(repo["release_downloads"], "release download", "release downloads"))
    if repo["total_views"] > 0:
        parts.append(format_count(repo["total_views"], "view", "views"))
    if repo["stars"] > 0:
        parts.append(format_count(repo["stars"], "star", "stars"))
    if repo["forks"] > 0:
        parts.append(format_count(repo["forks"], "fork", "forks"))
    detail = " · ".join(parts) if parts else "no recorded traffic yet"
    return f"- **[{repo['name']}]({repo['html_url']})** — {detail}"


def render_views_section(
    username: str,
    exclude_repos: list[str],
    summary: dict[str, int],
    ranked_by_clones: list[dict[str, Any]],
    ranked_by_views: list[dict[str, Any]],
    tracking_since: str,
    updated_at: str,
) -> str:
    top_viewed_nonzero = [r for r in ranked_by_views if r["total_views"] > 0][:5]
    quick_view_links = " · ".join(
        f"[{r['name']}]({r['html_url']}) (`{format_int(r['total_views'])}`)"
        for r in top_viewed_nonzero
    )

    excluded_note = ""
    if exclude_repos:
        formatted = ", ".join(f"<code>{r}</code>" for r in sorted(exclude_repos))
        excluded_note = f" (excluding {formatted})"

    lines: list[str] = [
        "## Repository Page Views",
        "",
        (
            "Total browser visits to my public repository pages on GitHub — kept separate from "
            "`git clone` operations and release downloads above. Because GitHub only exposes traffic "
            f"for the last 14 days, daily page views are archived automatically starting from **{tracking_since}**."
        ),
        "",
        "<picture>",
        '  <source media="(prefers-color-scheme: dark)" srcset="./assets/stats-views-dark.svg">',
        '  <source media="(prefers-color-scheme: light)" srcset="./assets/stats-views-light.svg">',
        '  <img alt="Repository Page Views" src="./assets/stats-views-light.svg" width="100%">',
        "</picture>",
    ]

    if quick_view_links:
        lines.extend(["", f"**Most visited:** {quick_view_links}"])

    if ranked_by_clones:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>Browse all {len(ranked_by_clones)} public repositories (clones, downloads, views)</summary>",
                "",
                *(_format_repo_bullet(r) for r in ranked_by_clones),
                "",
                "</details>",
            ]
        )

    lines.extend(
        [
            "",
            (
                f"<sub>Scope: {summary['public_repos']} active public repositories owned by "
                f"<code>{username}</code>{excluded_note} · Last updated: **{updated_at}**</sub>"
            ),
        ]
    )
    return "\n".join(lines)


def replace_marker_block(content: str, start_marker: str, end_marker: str, body: str) -> str:
    replacement = f"{start_marker}\n{body}\n{end_marker}"
    pattern = re.compile(
        rf"{re.escape(start_marker)}.*?{re.escape(end_marker)}",
        flags=re.DOTALL,
    )
    if pattern.search(content):
        return pattern.sub(lambda _: replacement, content, count=1)
    raise RuntimeError(f"Missing required README markers: {start_marker} ... {end_marker}")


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
    username: str,
    exclude_repos: list[str],
    tracking_since: str,
    updated_at_display: str,
    summary: dict[str, int],
    repos_data: dict[str, Any],
    history_payload: dict[str, Any],
    data_path: Path,
    readme_path: Path,
    assets_dir: Path,
    dry_run: bool,
) -> None:
    by_clones, by_views = build_ranked_lists(repos_data)
    top_viewed = [r for r in by_views if r["total_views"] > 0][:5] or by_views[:5]

    top_md = render_top_section(
        summary=summary,
        top_cloned=by_clones,
        tracking_since=tracking_since,
        updated_at=updated_at_display,
    )
    views_md = render_views_section(
        username=username,
        exclude_repos=exclude_repos,
        summary=summary,
        ranked_by_clones=by_clones,
        ranked_by_views=by_views,
        tracking_since=tracking_since,
        updated_at=updated_at_display,
    )

    readme_content = readme_path.read_text(encoding="utf-8")
    readme_content = replace_marker_block(readme_content, TOP_START_MARKER, TOP_END_MARKER, top_md)
    readme_content = replace_marker_block(readme_content, VIEWS_START_MARKER, VIEWS_END_MARKER, views_md)

    svgs = {
        "stats-overview-dark.svg": render_overview_svg(
            "dark", summary, by_clones, tracking_since, updated_at_display
        ),
        "stats-overview-light.svg": render_overview_svg(
            "light", summary, by_clones, tracking_since, updated_at_display
        ),
        "stats-views-dark.svg": render_views_svg(
            "dark", summary, top_viewed, tracking_since
        ),
        "stats-views-light.svg": render_views_svg(
            "light", summary, top_viewed, tracking_since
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
    top_limit: int = 5,
    dry_run: bool = False,
    assets_dir: Path | None = None,
) -> dict[str, Any]:
    del top_limit  # Top-5 cards are fixed by SVG layout.
    resolved_assets_dir = assets_dir or (readme_path.resolve().parent / "assets")

    now_utc = datetime.now(timezone.utc)
    updated_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_at_display = now_utc.strftime("%Y-%m-%d %H:%M UTC")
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

    summary = {
        "public_repos": len(updated_repos_data),
        "total_clones": sum(r["totals"]["clones"] for r in updated_repos_data.values()),
        "clones_14d": sum(r["last_14d"]["clones"] for r in updated_repos_data.values()),
        "total_views": sum(r["totals"]["views"] for r in updated_repos_data.values()),
        "views_14d": sum(r["last_14d"]["views"] for r in updated_repos_data.values()),
        "release_downloads": sum(r["release_downloads"] for r in updated_repos_data.values()),
        "stars": sum(r["stars"] for r in updated_repos_data.values()),
        "forks": sum(r["forks"] for r in updated_repos_data.values()),
    }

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
        username=username,
        exclude_repos=sorted(exclude_repos),
        tracking_since=tracking_since,
        updated_at_display=updated_at_display,
        summary=summary,
        repos_data=sorted_repos_data,
        history_payload=new_history,
        data_path=data_path,
        readme_path=readme_path,
        assets_dir=resolved_assets_dir,
        dry_run=dry_run,
    )

    return {"summary": summary, "tracking_since": tracking_since, "updated_at": updated_at_display}


def render_from_history(data_path: Path, readme_path: Path, assets_dir: Path) -> dict[str, Any]:
    """Re-render SVG cards and README.md directly from existing data/traffic_history.json."""
    history = load_history(data_path)
    repos_data = history.get("repos") or {}
    if not repos_data:
        raise RuntimeError(f"No repository history found in {data_path}.")

    username = history.get("username", "tiadiff")
    excluded = history.get("excluded_repos", ["tiadiff"])
    tracking_since = history.get("tracking_since", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    raw_updated = history.get("last_updated", "")
    if len(raw_updated) >= 16 and "T" in raw_updated:
        updated_at_display = f"{raw_updated[:10]} {raw_updated[11:16]} UTC"
    else:
        updated_at_display = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    summary = {
        "public_repos": len(repos_data),
        "total_clones": sum(int((r.get("totals") or {}).get("clones", 0)) for r in repos_data.values()),
        "clones_14d": sum(int((r.get("last_14d") or {}).get("clones", 0)) for r in repos_data.values()),
        "total_views": sum(int((r.get("totals") or {}).get("views", 0)) for r in repos_data.values()),
        "views_14d": sum(int((r.get("last_14d") or {}).get("views", 0)) for r in repos_data.values()),
        "release_downloads": sum(int(r.get("release_downloads", 0)) for r in repos_data.values()),
        "stars": sum(int(r.get("stars", 0)) for r in repos_data.values()),
        "forks": sum(int(r.get("forks", 0)) for r in repos_data.values()),
    }
    history["summary"] = summary

    write_outputs(
        username=username,
        exclude_repos=list(excluded),
        tracking_since=tracking_since,
        updated_at_display=updated_at_display,
        summary=summary,
        repos_data=repos_data,
        history_payload=history,
        data_path=data_path,
        readme_path=readme_path,
        assets_dir=assets_dir,
        dry_run=False,
    )
    return {"summary": summary, "tracking_since": tracking_since, "updated_at": updated_at_display}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Update GitHub public repository statistics.")
    parser.add_argument(
        "--username",
        default=os.environ.get("GITHUB_USERNAME", "tiadiff"),
        help="GitHub username to scan public repositories for (default: tiadiff).",
    )
    parser.add_argument(
        "--exclude",
        default=os.environ.get("EXCLUDE_REPOS", "tiadiff"),
        help="Comma-separated repository names to exclude (default: tiadiff).",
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

    if args.render_only:
        try:
            result = render_from_history(
                data_path=Path(args.data_file),
                readme_path=Path(args.readme),
                assets_dir=Path(args.assets_dir),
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

        exclude_set = {item.strip().lower() for item in args.exclude.split(",") if item.strip()}
        try:
            result = collect_and_update(
                username=args.username,
                token=token,
                exclude_repos=exclude_set,
                data_path=Path(args.data_file),
                readme_path=Path(args.readme),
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
