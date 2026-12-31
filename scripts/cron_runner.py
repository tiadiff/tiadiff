#!/usr/bin/env python3
"""Silent local cron runner for updating and pushing GitHub public repo stats.

Designed to be invoked by Windows Task Scheduler via pythonw.exe (zero console
window popup) or interactively via setup-cron-stats.bat (--verbose).
Uses the already-authenticated GitHub CLI (gh) keyring token in memory so no
personal access tokens or secrets need to be stored on disk.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO
from xml.sax.saxutils import escape as xml_escape

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
LOG_DIR = REPO_ROOT / "logs"
LOG_FILE = LOG_DIR / "stats-cron.log"
LOCK_FILE = LOG_DIR / ".cron.lock"
LOCK_BYTE_OFFSET = 64
MAX_LOG_LINES = 300
CMD_TIMEOUT_SECONDS = 120
EXIT_LOCK_BUSY = 2

_LOCK_HANDLE: BinaryIO | None = None

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

sys.path.insert(0, str(SCRIPT_DIR))
import update_stats  # noqa: E402


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def send_windows_notification(title: str, message: str) -> None:
    """Display a native Windows toast notification without opening a console window."""
    if os.name != "nt":
        return
    safe_title = xml_escape(title)
    safe_message = xml_escape(message)
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$xml.LoadXml($env:TIADIFF_TOAST_XML); "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast);"
    )
    toast_xml = (
        "<toast><visual><binding template='ToastGeneric'>"
        f"<text>{safe_title}</text>"
        f"<text>{safe_message}</text>"
        "</binding></visual></toast>"
    )
    env = os.environ.copy()
    env["TIADIFF_TOAST_XML"] = toast_xml
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_creation_flags(),
        )
    except Exception:
        pass


def find_executable(preferred_paths: list[str], fallback_name: str) -> str:
    for candidate in preferred_paths:
        if Path(candidate).is_file():
            return candidate
    found = shutil.which(fallback_name)
    if found:
        return found
    raise FileNotFoundError(f"Required executable not found: {fallback_name}")


def find_git() -> str:
    return find_executable(
        [
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
        ],
        "git",
    )


def find_gh() -> str:
    return find_executable(
        [
            r"C:\Program Files\GitHub CLI\gh.exe",
            str(Path.home() / "AppData" / "Local" / "Programs" / "GitHub CLI" / "gh.exe"),
        ],
        "gh",
    )


class Logger:
    def __init__(self, verbose: bool) -> None:
        self.verbose = verbose
        LOG_DIR.mkdir(parents=True, exist_ok=True)

    def log(self, message: str, *, error: bool = False) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        line = f"[{stamp}] {message}"
        with LOG_FILE.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
        if self.verbose:
            stream = sys.stderr if error else sys.stdout
            print(line, file=stream, flush=True)

    def trim(self) -> None:
        if not LOG_FILE.exists():
            return
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > MAX_LOG_LINES:
            LOG_FILE.write_text(
                "\n".join(lines[-MAX_LOG_LINES:]) + "\n",
                encoding="utf-8",
                newline="\n",
            )


def acquire_lock() -> tuple[bool, str | None]:
    """Acquire an OS-level non-blocking lock so dead processes can never leave stale locks."""
    global _LOCK_HANDLE
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handle = LOCK_FILE.open("a+b", buffering=0)
    try:
        os.set_inheritable(handle.fileno(), False)
    except OSError:
        pass

    try:
        if os.name == "nt":
            handle.seek(LOCK_BYTE_OFFSET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder_pid: str | None = None
        try:
            handle.seek(0)
            raw = handle.read(32).decode("ascii", errors="replace").strip()
            if raw.isdigit():
                holder_pid = raw
        except OSError:
            pass
        handle.close()
        return False, holder_pid

    try:
        handle.seek(0)
        handle.truncate(0)
        handle.write(f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass

    _LOCK_HANDLE = handle
    return True, None


def release_lock() -> None:
    """Release the OS-level lock and remove the lock file if idle."""
    global _LOCK_HANDLE
    handle = _LOCK_HANDLE
    _LOCK_HANDLE = None
    if handle is not None:
        try:
            if os.name == "nt":
                handle.seek(LOCK_BYTE_OFFSET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def run_cmd(
    args: list[str],
    *,
    cwd: Path = REPO_ROOT,
    check: bool = True,
    timeout: int = CMD_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(
        args,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_creation_flags(),
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(args)} | {detail}")
    return result


def wait_for_github_network(logger: Logger, max_wait_seconds: int = 60) -> None:
    """Wait briefly for network connectivity (e.g. right after Windows boot/wake)."""
    deadline = time.monotonic() + max_wait_seconds
    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(
            "https://api.github.com/zen",
            headers={"User-Agent": "tiadiff-local-cron"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"GitHub unreachable after {max_wait_seconds}s: {exc}") from exc
            if attempt == 1:
                logger.log("Waiting for network connectivity to api.github.com...")
            time.sleep(5)


def get_gh_token(gh_exe: str) -> str:
    res = run_cmd([gh_exe, "auth", "token"], check=False)
    token = res.stdout.strip()
    if res.returncode != 0 or not token:
        raise RuntimeError(
            "GitHub CLI is not authenticated. Run 'gh auth login' and try again."
        )
    return token


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local GitHub public repo stats update.")
    parser.add_argument("--username", default=os.environ.get("GITHUB_USERNAME", "tiadiff"))
    parser.add_argument(
        "--exclude",
        default=os.environ.get("EXCLUDE_REPOS", update_stats.DEFAULT_EXCLUDE_REPOS),
    )
    parser.add_argument(
        "--top",
        type=int,
        default=int(os.environ.get("TOP_REPOS_LIMIT", str(update_stats.FEATURED_COUNT))),
    )
    parser.add_argument("--prepare", action="store_true", help="Update files only, with no Git operations.")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--verbose", action="store_true", help="Echo log output to console.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch stats without writing or pushing.")
    parser.add_argument("--no-push", action="store_true", help="Update and commit locally without pushing.")
    parser.add_argument("--notify", action="store_true", help="Show a Windows toast notification on completion or error.")
    args = parser.parse_args()

    logger = Logger(verbose=args.verbose)

    locked, holder_pid = acquire_lock()
    if not locked:
        pid_note = f" (PID {holder_pid})" if holder_pid else ""
        logger.log(f"Another stats update is already running{pid_note}; skipping.")
        return EXIT_LOCK_BUSY if args.verbose else 0

    try:
        git_exe = find_git()
        gh_exe = find_gh()
        logger.log(f"Starting stats update for '{args.username}' (dry_run={args.dry_run}).")

        wait_for_github_network(logger)
        account = run_cmd([gh_exe, "api", "--hostname", "github.com", "user", "--jq", ".login"]).stdout.strip()
        if account.casefold() != args.username.casefold():
            raise RuntimeError("GitHub CLI is not signed in as the requested profile owner.")
        token = get_gh_token(gh_exe)
        outputs = [
            "README.md",
            "data/traffic_history.json",
            ":(glob)assets/stats-overview-*.svg",
        ]
        if not args.dry_run and not args.prepare:
            branch = run_cmd([git_exe, "branch", "--show-current"]).stdout.strip()
            destination = run_cmd([git_exe, "remote", "get-url", "--push", "origin"]).stdout.strip()
            slug = f"{args.username}/{args.username}".casefold()
            if branch != args.branch or destination.removesuffix(".git").casefold() not in {
                f"https://github.com/{slug}", f"git@github.com:{slug}",
            }:
                raise RuntimeError("Check the profile branch and origin before publishing.")
            if run_cmd([git_exe, "status", "--porcelain", "--untracked-files=no"]).stdout.strip():
                raise RuntimeError("Tracked edits are present. Commit or save them before updating.")
            logger.log(f"Syncing with origin/{args.branch}...")
            try:
                run_cmd([git_exe, "pull", "--rebase", "origin", args.branch])
            except Exception:
                run_cmd([git_exe, "rebase", "--abort"], check=False)
                raise

        exclude_set = {item.strip().lower() for item in args.exclude.split(",") if item.strip()}
        result = update_stats.collect_and_update(
            username=args.username,
            token=token,
            exclude_repos=exclude_set,
            data_path=REPO_ROOT / "data" / "traffic_history.json",
            readme_path=REPO_ROOT / "README.md",
            assets_dir=REPO_ROOT / "assets",
            top_limit=max(1, args.top),
            dry_run=args.dry_run,
            progress_cb=logger.log,
        )

        s = result["summary"]
        logger.log(
            f"Stats collected ({s['public_repos']} public repos) | "
            f"Clones: {s['total_clones']} (14d: {s['clones_14d']}) | "
            f"Views: {s['total_views']} (14d: {s['views_14d']}) | "
            f"Release downloads: {s['release_downloads']} | "
            f"Stars: {s['stars']} | Forks: {s['forks']} | "
            f"Updated: {result['updated_at']}"
        )

        if args.dry_run:
            logger.log("Dry run complete; no files or git commits were modified.")
            return 0

        if args.prepare:
            logger.log("Files generated locally. No Git operations performed.")
            return 0

        run_cmd([git_exe, "add", "-A", "--", *outputs])
        diff_check = run_cmd([git_exe, "diff", "--cached", "--quiet", "--", *outputs], check=False)
        if diff_check.returncode == 1:
            run_cmd(
                [
                    git_exe,
                    "-c",
                    f"user.name={BOT_NAME}",
                    "-c",
                    f"user.email={BOT_EMAIL}",
                    "commit",
                    "-m",
                    "chore(stats): update public repository statistics",
                    "--only", "--", *outputs,
                ]
            )
            logger.log("Committed updated README.md, assets/, and data/traffic_history.json.")
        else:
            logger.log("No new stats diff to commit.")

        if args.no_push:
            logger.log("Skipping git push (--no-push).")
            if args.notify:
                send_windows_notification(
                    "Tiadiff Stats Updated",
                    f"{s['public_repos']} public repos | Clones: {s['total_clones']} | Views: {s['total_views']} (local only)",
                )
            return 0

        ahead = run_cmd(
            [git_exe, "rev-list", "--count", f"origin/{args.branch}..HEAD"]
        ).stdout.strip()
        if ahead.isdigit() and int(ahead) > 0:
            run_cmd([git_exe, "push", "origin", args.branch])
            logger.log(f"Pushed {ahead} commit(s) to origin/{args.branch}.")
            push_note = "pushed to GitHub"
        else:
            logger.log(f"Branch '{args.branch}' is already up to date with origin.")
            push_note = "up to date"

        if args.notify:
            send_windows_notification(
                "Tiadiff Stats Updated",
                f"{s['public_repos']} repos | Clones: {s['total_clones']} | Views: {s['total_views']} ({push_note})",
            )

        return 0
    except Exception as exc:
        logger.log(f"ERROR: {exc}", error=True)
        if args.notify:
            send_windows_notification(
                "Tiadiff Stats Update Failed",
                f"{exc} (see logs/stats-cron.log)",
            )
        return 1
    finally:
        logger.trim()
        release_lock()


if __name__ == "__main__":
    raise SystemExit(main())
