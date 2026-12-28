#!/usr/bin/env python3
"""Feature six public apps outside the GitHub pins, with optional traffic charts.

Uses only the Python standard library so automation runs with zero external
dependencies. Daily clone and view counts from GitHub's 14-day Traffic API are
merged monotonically into data/traffic_history.json to build cumulative totals.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import sys
import textwrap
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

SHOWCASE_SIZE = 6
# These never contribute to either charts or totals, even with an explicit --exclude.
ALWAYS_HIDDEN = frozenset(DEFAULT_EXCLUDE_REPOS.casefold().split(","))
HIDDEN_IDS = frozenset({1475035188})
# The other hand-picked apps take priority only when not already on the profile.
EDITOR_PICKS = (
    "DesktopStreamer",
    "FrameInterpolation-macOS",
    "MacTorrent",
    "Guitar-NeurAmpli",
    "librecodecs-HEVC_HEIC_AV1_MPEG2_DTS",
)
# Display titles, platform and short, concrete descriptions for the profile.
APP_COPY = {
    "DesktopStreamer": ("DesktopStreamer", "Windows", "Stream your PC screen and audio to a browser on your Wi-Fi."),
    "FrameInterpolation-macOS": ("FrameInterpolation", "macOS", "Smooth games and videos in a live window overlay."),
    "Creality-SparkX-CronoPrint": ("CronoPrint", "Windows", "Track live prints, filament and costs on the SPARKX i7."),
    "Creality-PrintMelody": ("PrintMelody", "Windows", "Compose start and finish tunes for your SPARKX i7."),
    "GameBoy-Emulator": ("GameBoy Emulator", "Windows", "Play Game Boy titles with a virtual handheld or a gamepad."),
    "cline-studio": ("Cline Studio", "VS Code", "Work with local AI models in a full-window coding panel."),
    "Guitar-NeurAmpli": ("Guitar NeurAmpli", "Windows", "Shape your guitar tone with a virtual amp and cabinet."),
    "MacTorrent": ("MacTorrent", "macOS", "Manage BitTorrent transfers in a small native client."),
    "librecodecs-HEVC_HEIC_AV1_MPEG2_DTS": ("LibreCodecs", "Windows", "Open HEIC photos and HEVC or AV1 videos in Windows apps."),
    "Creality-Print-VisionAI": ("Print Vision AI", "Windows", "Monitor prints and detect stringing from the camera feed."),
    "creality-sparkx-widgety": ("SPARKX Widgety", "Windows", "Follow a print from the Windows system tray."),
    "Intelligent-Photo-Deleter": ("Intelligent Photo Deleter", "Windows", "Sort and clean up a camera roll, including HEIC files."),
    "Ai-SceneExplainer": ("Scene Explainer", "Opera GX", "Get an explanation of the movie scene you are watching."),
}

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

THEMES = {
    "light": {
        "bg": "#ffffff", "border": "#d1d9e0", "text": "#1f2328", "muted": "#59636e",
        "track": "#e9eff4", "visitors": "#107967", "cloners": "#2864cd",
    },
    "dark": {
        "bg": "#0d1117", "border": "#30363d", "text": "#f0f6fc", "muted": "#a5b2c0",
        "track": "#222d38", "visitors": "#52d2ae", "cloners": "#79adff",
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
    """Fetch a REST resource or send a read-only query to GitHub GraphQL."""
    if urllib.parse.urlsplit(url).netloc != "api.github.com" or not url.startswith("https://"):
        raise ValueError("Only GitHub API requests are supported.")
    body = json.dumps(query).encode("utf-8") if query is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {token}",
    }

    if body is not None:
        headers["Content-Type"] = "application/json"

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, data=body, headers=headers)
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
    """Include public release history even when an app has since been archived."""
    query = urllib.parse.urlencode({"type": "owner", "per_page": 100, "sort": "full_name"})
    url = f"{API_BASE}/users/{urllib.parse.quote(username)}/repos?{query}"
    raw_repos = github_get_paginated(url, token)

    public_repos: list[dict[str, Any]] = []
    for repo in raw_repos:
        if repo.get("private") is not False or repo.get("disabled"):
            continue
        if repo.get("visibility", "public") != "public" or repo.get("id") in HIDDEN_IDS:
            continue
        owner_login = (repo.get("owner") or {}).get("login", "")
        if owner_login.lower() != username.lower():
            continue
        name = repo.get("name", "")
        if not name or name.lower() in exclude_repos or name.casefold() in ALWAYS_HIDDEN:
            continue
        public_repos.append(repo)

    return public_repos


def fetch_pins(username: str, token: str) -> set[str]:
    """Read current personal profile pins. Never guess when the API is unavailable."""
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
    response, _ = github_get(f"{API_BASE}/graphql", token, query=request)
    if not response or response.get("errors"):
        raise RuntimeError("Could not verify GitHub pins. The published profile was not changed.")
    nodes = response["data"]["user"]["pinnedItems"]["nodes"]
    return {node["nameWithOwner"].casefold() for node in nodes}


def fetch_release_downloads(owner: str, repo_name: str, token: str) -> tuple[int, int, str]:
    """Public asset downloads and the newest usable release (prefer stable builds)."""
    url = (
        f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
        f"{urllib.parse.quote(repo_name)}/releases?per_page=100"
    )
    releases = [r for r in github_get_paginated(url, token) if not r.get("draft")]
    downloads = sum(
        int(asset.get("download_count", 0))
        for release in releases
        for asset in release.get("assets") or []
    )
    available = [r for r in releases if r.get("assets") and r.get("tag_name")]
    latest = max(
        available,
        key=lambda r: (not r.get("prerelease"), r.get("published_at") or ""),
        default={},
    )
    return len(releases), downloads, latest.get("tag_name", "")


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


def app_details(name: str, info: dict[str, Any]) -> tuple[str, str, str]:
    if name in APP_COPY:
        return APP_COPY[name]
    description = " ".join((info.get("description") or "").split())
    return (
        textwrap.shorten(name.replace("-", " ").replace("_", " "), 30, placeholder="…"),
        info.get("language") or "Open source",
        textwrap.shorten(description, 62, placeholder="…") or "See the project for features and setup.",
    )


def app_score(info: dict[str, Any]) -> float:
    """Temper spikes in clones; prefer downloads and recent distinct visitors."""
    activity = info.get("last_14d") or {}
    return (
        2 * math.log1p(info.get("release_downloads", 0))
        + 1.5 * math.log1p(activity.get("unique_visitors") or 0)
        + math.log1p(activity.get("unique_cloners") or 0)
        + math.log1p(info.get("stars", 0) + info.get("forks", 0))
    )


def choose_apps(repos: dict[str, Any]) -> list[str]:
    """Reserve editorial spots, then rank other unpinned, downloadable apps."""
    eligible = {
        name: info for name, info in repos.items()
        if name.casefold() not in ALWAYS_HIDDEN
        and info.get("id") not in HIDDEN_IDS
        and info.get("pinned") is False
        and not any(info.get(key) for key in ("fork", "private", "disabled", "archived"))
        and info.get("release_tag")
    }
    picks = [name for name in EDITOR_PICKS if name in eligible]
    ranked = sorted(
        (name for name in eligible if name not in picks),
        key=lambda name: (-app_score(eligible[name]), name.casefold()),
    )
    selected = (picks + ranked)[:SHOWCASE_SIZE]
    if len(selected) != SHOWCASE_SIZE:
        raise RuntimeError("Need six unpinned apps with public downloads. Run a live refresh first.")
    return selected


def render_chart(
    theme: str, metric: str, selected: list[str], repos: dict[str, Any],
) -> str:
    """Render only the six displayed apps, in the same order as the links."""
    palette = THEMES[theme]
    color = palette[metric]
    title = "Unique visitors" if metric == "visitors" else "Unique cloners"
    values = [repos[name]["last_14d"].get("unique_" + metric) for name in selected]
    scale = max(1, *(value or 0 for value in values))
    height = 57 + len(selected) * 32
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="430" height="{height}" '
        f'viewBox="0 0 430 {height}" role="img">',
        f'<title>{title} by application over the past 14 days</title>',
        f'<rect x=".5" y=".5" width="429" height="{height - 1}" rx="13" '
        f'fill="{palette["bg"]}" stroke="{palette["border"]}"/>',
        f'<g font-family="-apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" fill="{palette["text"]}">',
        f'<circle cx="22" cy="25" r="5" fill="{color}"/>',
        f'<text x="36" y="31" font-size="18" font-weight="600">{title}</text>',
        f'<text x="410" y="30" font-size="13" text-anchor="end" fill="{palette["muted"]}">14 DAYS</text>',
    ]
    for i, (name, value) in enumerate(zip(selected, values)):
        y = 64 + i * 32
        label = app_details(name, repos[name])[0]
        short = label if len(label) <= 19 else label[:18] + "…"
        count = format_int(value) if value is not None else "—"
        parts.append(f'<g><title>{html.escape(name)}: {count}</title>')
        parts.append(f'<text x="18" y="{y}" font-size="15">{html.escape(short)}</text>')
        parts.append(
            f'<rect x="194" y="{y - 10}" width="151" height="9" rx="4.5" fill="{palette["track"]}"/>'
        )
        if value:
            width = max(3, round(151 * value / scale))
            parts.append(
                f'<rect x="194" y="{y - 10}" width="{width}" height="9" rx="4.5" fill="{color}"/>'
            )
        parts.append(
            f'<text x="410" y="{y}" font-size="15" font-weight="600" text-anchor="end">{count}</text></g>'
        )
    parts.extend(["</g>", "</svg>"])
    return "\n".join(parts) + "\n"


def render_readme_stats(
    selected: list[str], repos: dict[str, Any], updated_at: str,
) -> str:
    lines = ["### Featured apps", "", "<table>"]
    for index, name in enumerate(selected):
        info = repos[name]
        title, platform, description = app_details(name, info)
        url = html.escape(info["html_url"], quote=True)
        version = info["release_tag"]
        release = f"{url}/releases/tag/{urllib.parse.quote(version, safe='')}"
        version_label = " " + html.escape(version) if len(version) <= 12 else ""
        downloads = info["release_downloads"]
        caption = f"{format_int(downloads)} download" + ("s" if downloads != 1 else "")
        if index % 2 == 0:
            lines.append("<tr>")
        lines.extend([
            '<td width="50%" valign="top">',
            f'<strong><a href="{url}">{html.escape(title)}</a></strong> &nbsp;'
            f'<sub>{html.escape(platform)}</sub><br>',
            f'{html.escape(description)}<br>',
            f'<a href="{release}">↓ Get{version_label}</a> &nbsp; '
            f'<sub>{caption}</sub>',
            '</td>',
        ])
        if index % 2 == 1:
            lines.append("</tr>")
    total_downloads = sum(info["release_downloads"] for info in repos.values())
    projects = sum(bool(info.get("release_tag")) for info in repos.values())
    lines.extend([
        "</table>", "",
        "### Release downloads", "",
        f"**{format_int(total_downloads)}** file downloads across **{projects}** tracked public projects. "
        f"<sub>All versions · Updated {html.escape(updated_at)}</sub>",
        "", "<details>",
        "<summary>Unique visitors and cloners · last 14 days</summary>", "",
    ])
    for filename, alt in (("views", "Unique visitors"), ("overview", "Unique cloners")):
        path = f"./assets/stats-{filename}"
        lines.extend([
            '<picture>',
            f'  <source media="(prefers-color-scheme: dark)" srcset="{path}-dark.svg">',
            f'  <img alt="{alt} in 14 days" src="{path}-light.svg" width="49%">',
            '</picture>',
        ])
    lines.extend([
        "",
        "<sub>Traffic is unique per repository, not a measure of active users. "
        "Release downloads exclude automatic source archives and Git clones.</sub>",
        "", "</details>",
    ])
    return "\n".join(lines)


def update_readme_content(content: str, body: str) -> str:
    replacement = f"{STATS_START_MARKER}\n{body}\n{STATS_END_MARKER}"
    pattern = re.compile(
        rf"{re.escape(STATS_START_MARKER)}.*?{re.escape(STATS_END_MARKER)}",
        flags=re.DOTALL,
    )
    if pattern.search(content):
        return pattern.sub(lambda _: replacement, content, count=1)
    if STATS_START_MARKER in content or STATS_END_MARKER in content:
        raise RuntimeError("Incomplete stats markers; refusing to overwrite the profile.")
    return content.rstrip() + ("\n\n" if content.strip() else "") + replacement + "\n"


def write_outputs(
    *,
    updated_at: str,
    history_payload: dict[str, Any],
    data_path: Path,
    readme_path: Path,
    assets_dir: Path,
    dry_run: bool,
) -> list[str]:
    repos = history_payload["repos"]
    selected = choose_apps(repos)
    existing = readme_path.read_text(encoding="utf-8") if readme_path.exists() else ""
    body = render_readme_stats(selected, repos, updated_at)
    output = update_readme_content(existing, body)
    charts = {
        f"stats-{filename}-{theme}.svg": render_chart(theme, metric, selected, repos)
        for theme in THEMES
        for filename, metric in (("views", "visitors"), ("overview", "cloners"))
    }
    if not dry_run:
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assets_dir.mkdir(parents=True, exist_ok=True)
        data_path.write_text(
            json.dumps(history_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8", newline="\n",
        )
        for filename, chart in charts.items():
            (assets_dir / filename).write_text(chart, encoding="utf-8", newline="\n")
        readme_path.write_text(output, encoding="utf-8", newline="\n")
    return selected


def collect_and_update(
    username: str,
    token: str,
    exclude_repos: set[str],
    data_path: Path,
    readme_path: Path,
    dry_run: bool = False,
    assets_dir: Path | None = None,
) -> dict[str, Any]:
    resolved_assets_dir = assets_dir or (readme_path.resolve().parent / "assets")

    now_utc = datetime.now(timezone.utc)
    updated_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_at_svg, updated_at_readme = format_timestamps(now_utc)
    today_utc = now_utc.strftime("%Y-%m-%d")

    exclude_repos = {name.casefold() for name in exclude_repos} | ALWAYS_HIDDEN | {username.casefold()}
    pins = fetch_pins(username, token)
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
        unique_visitors = None
        unique_cloners = None

        try:
            clones_resp, _ = github_get(
                f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
                f"{urllib.parse.quote(name)}/traffic/clones?per=day",
                token,
            )
            clones_resp = clones_resp or {}
            clones_14d = int(clones_resp.get("count", 0))
            unique_cloners = int(clones_resp["uniques"]) if "uniques" in clones_resp else None
            clones_daily, clones_earliest = merge_daily_buckets(
                clones_daily, clones_resp.get("clones") or []
            )
            if clones_earliest and (earliest_day is None or clones_earliest < earliest_day):
                earliest_day = clones_earliest
            traffic_success_count += 1
        except GitHubAPIError as exc:
            if exc.status in (404, 451):
                continue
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
            unique_visitors = int(views_resp["uniques"]) if "uniques" in views_resp else None
            views_daily, views_earliest = merge_daily_buckets(
                views_daily, views_resp.get("views") or []
            )
            if views_earliest and (earliest_day is None or views_earliest < earliest_day):
                earliest_day = views_earliest
            traffic_success_count += 1
        except GitHubAPIError as exc:
            if exc.status in (404, 451):
                continue
            if exc.status == 403:
                traffic_forbidden_count += 1
            else:
                print(f"Warning: could not fetch views for {name}: {exc}", file=sys.stderr)

        try:
            releases_count, release_downloads, release_tag = fetch_release_downloads(owner, name, token)
        except GitHubAPIError as exc:
            if exc.status in (404, 451):
                continue
            release_tag = ""  # Never link an unavailable release.
            print(f"Warning: could not fetch releases for {name}: {exc}", file=sys.stderr)
            releases_count = int(prev_entry.get("releases_count", 0))
            release_downloads = int(prev_entry.get("release_downloads", 0))

        total_clones = max(sum(v["count"] for v in clones_daily.values()), clones_14d)
        total_views = max(sum(v["count"] for v in views_daily.values()), views_14d)
        stars = int(repo.get("stargazers_count", 0))
        forks = int(repo.get("forks_count", 0))

        updated_repos_data[name] = {
            "id": repo["id"],
            "html_url": f"https://github.com/{owner}/{name}",
            "pinned": f"{owner}/{name}".casefold() in pins,
            "description": repo.get("description") or "",
            "release_tag": release_tag,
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
                "unique_visitors": unique_visitors,
                "unique_cloners": unique_cloners,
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

    sorted_repos_data = dict(sorted(updated_repos_data.items(), key=lambda kv: kv[0].lower()))
    new_history = {
        "version": 2,
        "username": username,
        "excluded_repos": sorted(exclude_repos - ALWAYS_HIDDEN),
        "tracking_since": tracking_since,
        "last_updated": updated_at_iso,
        "summary": summary,
        "repos": sorted_repos_data,
    }

    selected = write_outputs(
        updated_at=updated_at_svg,
        history_payload=new_history,
        data_path=data_path,
        readme_path=readme_path,
        assets_dir=resolved_assets_dir,
        dry_run=dry_run,
    )
    return {
        "summary": summary, "tracking_since": tracking_since,
        "updated_at": updated_at_readme, "featured": selected,
    }


def render_from_history(
    data_path: Path,
    readme_path: Path,
    assets_dir: Path,
    exclude_repos: set[str] | None = None,
    dry_run: bool = False,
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
    effective_excluded |= ALWAYS_HIDDEN
    repos_data = {
        name: info
        for name, info in raw_repos_data.items()
        if name.lower() not in effective_excluded and info.get("id") not in HIDDEN_IDS
        and not info.get("private") and not info.get("disabled")
    }
    history["excluded_repos"] = sorted(effective_excluded - ALWAYS_HIDDEN)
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
    history["summary"] = summary
    selected = write_outputs(
        updated_at=updated_at_svg,
        history_payload=history,
        data_path=data_path,
        readme_path=readme_path,
        assets_dir=assets_dir,
        dry_run=dry_run,
    )
    return {
        "summary": summary, "tracking_since": tracking_since,
        "updated_at": updated_at_readme, "featured": selected,
    }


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
    # Accept legacy callers; the showcase always has six slots.
    parser.add_argument("--top", type=int, help=argparse.SUPPRESS)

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
                dry_run=args.dry_run,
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
                dry_run=args.dry_run,
                assets_dir=Path(args.assets_dir),
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    print("Featured apps:", ", ".join(result["featured"]))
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
