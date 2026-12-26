#!/usr/bin/env python3
"""Collect GitHub public repository traffic and engagement stats and update README.md.

Uses only the Python standard library so the workflow runs with zero external
dependencies. Daily clone and view counts from GitHub's 14-day Traffic API are
merged monotonically into a persistent JSON file to build cumulative totals
over time.
"""

from __future__ import annotations

import argparse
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
START_MARKER = "<!-- STATS:START -->"
END_MARKER = "<!-- STATS:END -->"
MAX_RETRIES = 3
REQUEST_TIMEOUT = 30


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
    """Return all public repositories owned by username, minus exclusions."""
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
    """Convert an ISO-8601 timestamp into a YYYY-MM-DD UTC date string."""
    return timestamp[:10]


def merge_daily_buckets(
    existing: dict[str, dict[str, int]],
    incoming: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, int]], str | None]:
    """Merge GitHub daily traffic buckets using max(), omitting zero-count days to keep history compact."""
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


def shields_badge(label: str, message: str, color: str) -> str:
    """Build a flat shields.io badge URL with safe escaping."""
    def _escape(text: str) -> str:
        escaped = text.replace("-", "--").replace("_", "__")
        return urllib.parse.quote(escaped, safe="")

    url = f"https://img.shields.io/badge/{_escape(label)}-{_escape(message)}-{color}?style=flat"
    return f"![{label}: {message}]({url})"


def escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def render_repo_rows(repos: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| Repository | Clones (Total / 14d) | Views (Total / 14d) | Release Downloads | Stars | Forks |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for repo in repos:
        name = escape_md_cell(repo["name"])
        url = repo["html_url"]
        clones_cell = f"{format_int(repo['total_clones'])} / {format_int(repo['clones_14d'])}"
        views_cell = f"{format_int(repo['total_views'])} / {format_int(repo['views_14d'])}"
        dl_cell = format_int(repo["release_downloads"])
        stars_cell = format_int(repo["stars"])
        forks_cell = format_int(repo["forks"])
        lines.append(
            f"| [{name}]({url}) | {clones_cell} | {views_cell} | {dl_cell} | {stars_cell} | {forks_cell} |"
        )
    return lines


def render_markdown(
    username: str,
    exclude_repos: list[str],
    tracking_since: str,
    updated_at: str,
    summary: dict[str, int],
    ranked_repos: list[dict[str, Any]],
    top_limit: int,
) -> str:
    badges = " ".join(
        [
            shields_badge("Public Repos", format_int(summary["public_repos"]), "2ea44f"),
            shields_badge("Clones", format_int(summary["total_clones"]), "0969da"),
            shields_badge("Views", format_int(summary["total_views"]), "8250df"),
            shields_badge("Release Downloads", format_int(summary["release_downloads"]), "1f883d"),
            shields_badge("Stars", format_int(summary["stars"]), "d29922"),
            shields_badge("Forks", format_int(summary["forks"]), "6e7781"),
        ]
    )

    lines: list[str] = [
        "## Public Repository Stats",
        "",
        badges,
        "",
        "| Metric | Total | Last 14 Days | Unique (14d)* |",
        "| :--- | ---: | ---: | ---: |",
        (
            f"| **Clones** | {format_int(summary['total_clones'])} "
            f"| {format_int(summary['clones_14d'])} "
            f"| {format_int(summary['unique_cloners_14d'])} |"
        ),
        (
            f"| **Views** | {format_int(summary['total_views'])} "
            f"| {format_int(summary['views_14d'])} "
            f"| {format_int(summary['unique_visitors_14d'])} |"
        ),
        f"| **Release Downloads** | {format_int(summary['release_downloads'])} | - | - |",
        f"| **Stars** | {format_int(summary['stars'])} | - | - |",
        f"| **Forks** | {format_int(summary['forks'])} | - | - |",
    ]

    if ranked_repos:
        top_repos = ranked_repos[:top_limit]
        lines.extend(["", "### Most Active Public Repositories", ""])
        lines.extend(render_repo_rows(top_repos))

        if len(ranked_repos) > top_limit:
            lines.extend(
                [
                    "",
                    "<details>",
                    f"<summary>View all {len(ranked_repos)} public repositories</summary>",
                    "",
                    *render_repo_rows(ranked_repos),
                    "",
                    "</details>",
                ]
            )

    excluded_note = ""
    if exclude_repos:
        formatted = ", ".join(f"<code>{r}</code>" for r in sorted(exclude_repos))
        excluded_note = f" (excluding {formatted})"

    lines.extend(
        [
            "",
            "<sub>",
            (
                f"Scope: {summary['public_repos']} public repositories owned by "
                f"<code>{username}</code>{excluded_note}. "
                f"Clones and views are tracked cumulatively since {tracking_since}; "
                "release downloads, stars, and forks are all-time totals. "
                "*14-day unique counts are summed per repository.<br>"
            ),
            f"Last updated: {updated_at}",
            "</sub>",
        ]
    )
    return "\n".join(lines)


def update_readme(readme_path: Path, rendered_section: str) -> str:
    content = readme_path.read_text(encoding="utf-8") if readme_path.exists() else ""
    replacement = f"{START_MARKER}\n{rendered_section}\n{END_MARKER}"

    pattern = re.compile(
        rf"{re.escape(START_MARKER)}.*?{re.escape(END_MARKER)}",
        flags=re.DOTALL,
    )
    if pattern.search(content):
        return pattern.sub(lambda _: replacement, content, count=1)

    separator = "\n\n" if content and not content.endswith("\n\n") else ""
    if content.endswith("\n") and not content.endswith("\n\n"):
        separator = "\n"
    return f"{content}{separator}{replacement}\n"


def collect_and_update(
    username: str,
    token: str,
    exclude_repos: set[str],
    data_path: Path,
    readme_path: Path,
    top_limit: int,
    dry_run: bool,
) -> dict[str, Any]:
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
    ranked_repos: list[dict[str, Any]] = []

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
        unique_cloners_14d = 0
        views_14d = 0
        unique_visitors_14d = 0

        # Fetch clones traffic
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
            traffic_success_count += 1
        except GitHubAPIError as exc:
            if exc.status == 403:
                traffic_forbidden_count += 1
            else:
                print(f"Warning: could not fetch clones for {name}: {exc}", file=sys.stderr)

        # Fetch views traffic
        try:
            views_resp, _ = github_get(
                f"{API_BASE}/repos/{urllib.parse.quote(owner)}/"
                f"{urllib.parse.quote(name)}/traffic/views?per=day",
                token,
            )
            views_resp = views_resp or {}
            views_14d = int(views_resp.get("count", 0))
            unique_visitors_14d = int(views_resp.get("uniques", 0))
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

        # Fetch release asset downloads (all-time)
        try:
            releases_count, release_downloads = fetch_release_downloads(owner, name, token)
        except GitHubAPIError as exc:
            print(f"Warning: could not fetch releases for {name}: {exc}", file=sys.stderr)
            releases_count = int(prev_entry.get("releases_count", 0))
            release_downloads = int(prev_entry.get("release_downloads", 0))

        for day_key in (*clones_daily.keys(), *views_daily.keys()):
            if earliest_day is None or day_key < earliest_day:
                earliest_day = day_key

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
                "unique_cloners": unique_cloners_14d,
                "views": views_14d,
                "unique_visitors": unique_visitors_14d,
            },
            "totals": {
                "clones": total_clones,
                "views": total_views,
            },
            "clones_daily": clones_daily,
            "views_daily": views_daily,
        }

        ranked_repos.append(
            {
                "name": name,
                "html_url": updated_repos_data[name]["html_url"],
                "total_clones": total_clones,
                "clones_14d": clones_14d,
                "unique_cloners_14d": unique_cloners_14d,
                "total_views": total_views,
                "views_14d": views_14d,
                "unique_visitors_14d": unique_visitors_14d,
                "release_downloads": release_downloads,
                "stars": stars,
                "forks": forks,
            }
        )

    if traffic_success_count == 0 and traffic_forbidden_count > 0:
        raise RuntimeError(
            "Traffic API returned HTTP 403 Forbidden for all repositories. "
            "Configure either a GitHub App (STATS_APP_CLIENT_ID + STATS_APP_PRIVATE_KEY) "
            "or a Personal Access Token (TRAFFIC_TOKEN) with repository 'Administration: Read-only' "
            "(or classic 'public_repo') permission across your repositories."
        )

    tracking_since = earliest_day or today_utc

    ranked_repos.sort(
        key=lambda r: (
            -r["total_clones"],
            -r["total_views"],
            -r["release_downloads"],
            -r["stars"],
            -r["forks"],
            r["name"].lower(),
        )
    )

    summary = {
        "public_repos": len(ranked_repos),
        "total_clones": sum(r["total_clones"] for r in ranked_repos),
        "clones_14d": sum(r["clones_14d"] for r in ranked_repos),
        "unique_cloners_14d": sum(r["unique_cloners_14d"] for r in ranked_repos),
        "total_views": sum(r["total_views"] for r in ranked_repos),
        "views_14d": sum(r["views_14d"] for r in ranked_repos),
        "unique_visitors_14d": sum(r["unique_visitors_14d"] for r in ranked_repos),
        "release_downloads": sum(r["release_downloads"] for r in ranked_repos),
        "stars": sum(r["stars"] for r in ranked_repos),
        "forks": sum(r["forks"] for r in ranked_repos),
    }

    new_history = {
        "version": 1,
        "username": username,
        "excluded_repos": sorted(exclude_repos),
        "tracking_since": tracking_since,
        "last_updated": updated_at_iso,
        "summary": summary,
        "repos": dict(sorted(updated_repos_data.items(), key=lambda kv: kv[0].lower())),
    }

    rendered = render_markdown(
        username=username,
        exclude_repos=sorted(exclude_repos),
        tracking_since=tracking_since,
        updated_at=updated_at_display,
        summary=summary,
        ranked_repos=ranked_repos,
        top_limit=top_limit,
    )

    new_readme = update_readme(readme_path, rendered)

    if not dry_run:
        data_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.write_text(
            json.dumps(new_history, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        readme_path.write_text(new_readme, encoding="utf-8", newline="\n")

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
        "--top",
        type=int,
        default=int(os.environ.get("TOP_REPOS_LIMIT", "10")),
        help="Number of top repositories shown outside the collapsible section (default: 10).",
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
        "--dry-run",
        action="store_true",
        help="Fetch stats and print summary without modifying files.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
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
            top_limit=max(1, args.top),
            dry_run=args.dry_run,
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
