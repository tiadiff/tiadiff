#!/usr/bin/env python3
"""Keep https://tiadiff.github.io in line with the public repositories, without opening a window.

Started by the scheduled task of setup-cron-sito.bat (pythonw.exe), or by hand with --verbose.
The texts, the pictures and the rules are in the repository of the site (sync.py). This runner only:

1. makes a fresh copy of the site in logs/site-run, so that a power cut can never damage the next run;
2. lets sync.py draft the pages of new projects and releases;
3. publishes them with one commit, only if the tests, the build and the checks of the site pass;
4. waits for the site to be online, then lets sync.py complete the new repositories on GitHub.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cron_runner as common  # noqa: E402

# Same log, lock and notifications as the statistics, in files of their own.
common.LOG_FILE = common.LOG_DIR / "site-cron.log"
common.LOCK_FILE = common.LOG_DIR / ".site-cron.lock"

OWNER = "tiadiff"
SITE = f"{OWNER}/{OWNER}.github.io"
ADDRESS = f"https://{OWNER}.github.io"
WORK = common.LOG_DIR / "site-run"
REPORT = common.LOG_DIR / ".site-report.json"
STATE = common.LOG_DIR / "site-cron.json"
CHECKS = (("-m", "unittest", "discover", "-s", "tests"), ("build.py", "--offline"), ("check.py",))
KINDS = {
    "added": "Nuova nel sito",
    "rewritten": "Pagina riscritta dal README",
    "released": "Versione aggiornata",
    "refreshed": "Testi aggiornati",
    "removed": "Voce automatica tolta",
}
REASONS = {
    "the README is too short": "il README è troppo breve per ricavarne una pagina",
    "the description and the introduction": "descrizione e introduzione del README sono troppo brevi",
    "no good title or description": "serve una descrizione più lunga su GitHub",
    "already used by another page": "titolo o descrizione sono uguali a quelli di un’altra pagina",
    "no similar project": "nessun progetto simile nel catalogo",
    "it is in the catalog": "è nel catalogo, ma non è più un progetto pubblico",
}


def python() -> str:
    """python.exe beside pythonw.exe: its output can be read, and its window stays hidden."""
    console = Path(sys.executable).with_name("python.exe")
    return str(console) if os.name == "nt" and console.is_file() else sys.executable


def remove(folder: Path) -> None:
    """Delete the copy of the site, read-only files of Git included."""
    if folder != WORK or not folder.exists():
        return
    for path in folder.rglob("*"):
        if path.is_file():
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    shutil.rmtree(folder, ignore_errors=True)


def site(*arguments: str, timeout: int = 900) -> Any:
    return common.run_cmd([python(), "-B", *arguments], cwd=WORK, check=False, timeout=timeout)


def ask_sync(*arguments: str) -> dict[str, Any]:
    """Run sync.py in the copy of the site and read its report."""
    REPORT.unlink(missing_ok=True)
    done = site("sync.py", *arguments, "--report", str(REPORT))
    if done.returncode != 0:
        raise RuntimeError(f"sync.py: {(done.stderr or done.stdout).strip()[-600:]}")
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    REPORT.unlink(missing_ok=True)
    return report


def problems_of_site() -> str:
    """What the tests, the build and the checks say. Nothing means that it can be published."""
    for arguments in CHECKS:
        done = site(*arguments)
        if done.returncode != 0:
            return f"{' '.join(arguments)}: {(done.stdout + chr(10) + done.stderr).strip()}"
    return ""


def to_blame(problems: str, changes: list[dict[str, Any]]) -> set[str]:
    """The projects named by a failed check, so that one of them cannot hold back the others."""
    return {
        item["repo"].lower()
        for item in changes
        if item.get("url", "-").removeprefix(ADDRESS) in problems
        or re.search(rf"(?m)^{re.escape(item['repo'])}:", problems)
    }


def message(report: dict[str, Any]) -> str:
    """The message of the commit, in the words used by the site."""
    lines = [f"Add {item['name']} to the catalog" for item in report["added"]]
    lines += [f"Offer {item['name']} {item['version'].lstrip('v')} with a page drafted from its README" for item in report["rewritten"]]
    lines += [f"Offer {item['name']} {item['version'].lstrip('v')}" for item in report["released"]]
    lines += [f"Update the page of {item['name']} from its README" for item in report["refreshed"]]
    lines += [f"Remove the draft of {item['name']}" for item in report["removed"]]
    if len(lines) == 1:
        return lines[0]
    return f"Bring {len(lines)} projects of the catalog up to date\n\n" + "\n".join(f"- {line}" for line in lines)


def describe(report: dict[str, Any]) -> list[str]:
    lines = []
    for kind, label in KINDS.items():
        for item in report[kind]:
            version = f" {item['version']}" if item.get("version") else ""
            own = " (ha già un sito suo: aggiunta solo la scheda)" if item.get("own_page") else ""
            lines.append(f"{label}: {item['name']}{version}{own}" + (f" -> {item['url']}" if item.get("url") else ""))
    return lines


def advice(report: dict[str, Any]) -> list[str]:
    """What only the owner can do."""
    lines = []
    for repo, reason in report["waiting"].items():
        known = next((text for start, text in REASONS.items() if start in reason), reason)
        release = re.match(r"(\S+) is out, but", reason)
        lines.append(f"In attesa: {repo}{' ' + release.group(1) if release else ''}, {known}")
    for repo, found in report["doubts"].items():
        words = ", ".join(f'"{" ".join(item.split()[:2])}"' for item in found)
        lines.append(f"Da correggere su GitHub: la descrizione di {repo} dice {words}, il README no")
    return lines


def publish(logger: common.Logger, git: str, excluded: set[str], dry_run: bool) -> tuple[dict[str, Any], str, set[str]]:
    """Return the report of sync.py, the commit that has been published, if any, and the projects left out by the checks."""
    skipped: set[str] = set()
    for _ in range(4):
        remove(WORK)
        common.run_cmd([git, "clone", "--quiet", "--depth", "1", f"https://github.com/{SITE}.git", str(WORK)], timeout=300)
        names = ",".join(sorted(excluded | skipped))
        report = ask_sync(*(["--exclude", names] if names else []), *(["--dry-run"] if dry_run else []))
        changes = [item for kind in KINDS for item in report[kind]]
        if dry_run or not changes:
            return report, "", skipped

        logger.log(f"{len(changes)} novità: eseguo test, compilazione e controlli del sito...")
        problems = problems_of_site()
        if problems:
            blamed = to_blame(problems, changes) - skipped
            if not blamed:
                raise RuntimeError(f"Controlli non superati, non ho pubblicato nulla. {problems[:700]}")
            logger.log(f"Lascio fuori {', '.join(sorted(blamed))}: {problems[:400]}", error=True)
            skipped |= blamed
            continue

        common.run_cmd([git, "add", "-A", "--", "content/auto", "assets"], cwd=WORK)
        if common.run_cmd([git, "diff", "--cached", "--quiet"], cwd=WORK, check=False).returncode == 0:
            return report, "", skipped
        common.run_cmd([git, "commit", "--quiet", "-m", message(report)], cwd=WORK)
        pushed = common.run_cmd([git, "push", "--quiet", "origin", "HEAD:main"], cwd=WORK, check=False)
        if pushed.returncode == 0:
            return report, common.run_cmd([git, "rev-parse", "HEAD"], cwd=WORK).stdout.strip(), skipped
        if not re.search(r"rejected|fetch first|non-fast-forward", pushed.stderr):
            raise RuntimeError(f"git push: {pushed.stderr.strip()[-400:]}")
        logger.log("Il sito è cambiato nel frattempo: ricomincio da una copia nuova.")
    raise RuntimeError("Non sono riuscito a pubblicare dopo 4 tentativi.")


def wait_for_publication(gh: str, commit: str, minutes: int = 12) -> None:
    """Follow the workflow that builds and publishes the commit."""
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        time.sleep(15)
        answer = common.run_cmd([gh, "api", f"repos/{SITE}/actions/runs?head_sha={commit}&event=push&per_page=1"], check=False)
        runs = json.loads(answer.stdout)["workflow_runs"] if answer.returncode == 0 else []
        if runs and runs[0]["status"] == "completed":
            # A run is cancelled when a newer commit is waiting: that one publishes these pages too.
            if runs[0]["conclusion"] not in ("success", "cancelled"):
                raise RuntimeError(f"La pubblicazione su GitHub non è riuscita: {runs[0]['html_url']}")
            return
    raise RuntimeError(f"La pubblicazione non è finita in {minutes} minuti: https://github.com/{SITE}/actions")


def online(item: dict[str, Any]) -> bool:
    """Whether a page can be opened, with the title that has just been written."""
    for _ in range(12):
        request = urllib.request.Request(
            f"{item['url']}?t={int(time.time())}", headers={"User-Agent": "tiadiff-site-cron", "Cache-Control": "no-cache"})
        try:
            with urllib.request.urlopen(request, timeout=20) as answer:
                if html.escape(item.get("title", "")) in answer.read().decode("utf-8", "replace"):
                    return True
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(10)
    return False


def seo_lines(pages: list[dict[str, Any]], changed: set[str]) -> list[str]:
    return [
        f"SEO {page['repo']}: titolo {page['title']} caratteri, descrizione {page['description']}, {page['words']} parole, "
        f"{page['links_in']} pagine che la collegano, {page['questions']} domande, dati {' + '.join(page['data'])}, "
        f"sitemap {'sì' if page['sitemap'] else 'NO'}"
        for page in pages if page["repo"] in changed
    ]


def is_new_advice(lines: list[str]) -> bool:
    """Show the same advice once in the notifications, not at every run."""
    try:
        before = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        before = []
    STATE.write_text(json.dumps(lines, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return bool(set(lines) - set(before))


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish new repositories and releases on tiadiff.github.io.")
    parser.add_argument("--exclude", default="", help="Repositories to leave out, separated by commas.")
    parser.add_argument("--dry-run", action="store_true", help="Only say what would change.")
    parser.add_argument("--verbose", action="store_true", help="Echo log output to console.")
    parser.add_argument("--notify", action="store_true", help="Show a Windows notification for news and errors.")
    args = parser.parse_args()
    logger = common.Logger(verbose=args.verbose)

    locked, holder = common.acquire_lock()
    if not locked:
        logger.log(f"Un altro aggiornamento del sito è in corso{f' (PID {holder})' if holder else ''}: salto questo giro.")
        return common.EXIT_LOCK_BUSY if args.verbose else 0

    try:
        git, gh = common.find_git(), common.find_gh()
        logger.log("Confronto il sito con le repo pubbliche" + (" (anteprima, non pubblico nulla)." if args.dry_run else "."))
        common.wait_for_github_network(logger)
        account = common.run_cmd([gh, "api", "user", "--jq", ".login"]).stdout.strip()
        if account.casefold() != OWNER:
            raise RuntimeError(f"GitHub CLI ha fatto l'accesso come {account}, non come {OWNER}.")
        os.environ["GITHUB_TOKEN"] = common.get_gh_token(gh)
        if common.run_cmd([python(), "-c", "import PIL"], check=False).returncode != 0:
            raise RuntimeError("Manca Pillow, che serve per le immagini: avvia setup-cron-sito.bat per installarlo.")

        excluded = {name.strip().lower() for name in args.exclude.split(",") if name.strip()}
        report, commit, skipped = publish(logger, git, excluded, args.dry_run)
        news, hints = describe(report), advice(report)
        hints += [f"Lasciata fuori dai controlli: {name}" for name in sorted(skipped)]
        for line in news + hints:
            logger.log(line)
        if not news:
            logger.log("Nessuna novità: il sito è già aggiornato.")
        if args.dry_run:
            return 0

        if commit:
            changed = [item for kind in ("added", "rewritten", "released", "refreshed") for item in report[kind]]
            for line in seo_lines(ask_sync("--audit")["pages"], {item["repo"] for item in changed}):
                logger.log(line)
            logger.log(f"Commit {commit[:10]} inviato: aspetto la pubblicazione...")
            wait_for_publication(gh, commit)
            missing = [item["url"] for item in changed if not online(item)]
            if missing:
                raise RuntimeError(f"Pubblicato, ma non ancora visibile: {', '.join(missing)}")
            logger.log("Online. Bing e gli altri motori di IndexNow sono stati avvisati.")
        for item in ask_sync("--finish")["completed"]:
            logger.log(f"Completata su GitHub {item['repo']}: {', '.join(key for key in item if key != 'repo')}")

        fresh = is_new_advice(hints)
        if args.notify and (news or (hints and fresh)):
            common.send_windows_notification("Sito tiadiff aggiornato" if news else "Sito tiadiff: da guardare", " | ".join(news or hints)[:220])
        return 0
    except Exception as problem:  # noqa: BLE001  The log is the only place where a hidden run can speak
        logger.log(f"ERRORE: {problem}", error=True)
        if args.notify:
            common.send_windows_notification("Sito tiadiff: aggiornamento non riuscito", f"{str(problem)[:180]} (logs/site-cron.log)")
        return 1
    finally:
        remove(WORK)
        REPORT.unlink(missing_ok=True)
        logger.trim()
        common.release_lock()


if __name__ == "__main__":
    raise SystemExit(main())
