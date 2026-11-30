"""Install a GitHub release on a desktop installation, from the dashboard itself.

A desktop installation is a Git clone of the public repository, started with
``run.py`` or the Windows launcher, with no host-side updater. There the Install
button fast-forwards the clone to GitHub ``main``. A small helper, started
outside the server, then waits for the server to exit, syncs the locked
environment with uv and starts the dashboard again with the same command. If the
sync fails, the clone goes back to the commit it was on and that environment is
restored, so the dashboard always restarts on code whose dependencies are
installed. Private data, the config file and the caches are untracked and never
touched.

Installations with the host-side updater (``auto_update_enabled`` and its
deployed-head file) keep using it. ``PORTFOLIO_SELF_UPDATE=off`` turns this off.

This file also runs as the helper (``python self_update.py '<json>'``), with the
base interpreter rather than the environment being synced, so it imports only
the standard library.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

OFFICIAL_REPOSITORY = "github.com/leopalanca/portfolio-dashboard"
BRANCH = "main"
# A helper that never reported back (killed, machine slept) must not block the next try.
STALE_AFTER_SECONDS = 15 * 60
SYNC_TIMEOUT_SECONDS = 20 * 60
EXIT_TIMEOUT_SECONDS = 60
# Windows process creation flags (subprocess only defines them on Windows).
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class UpdateError(RuntimeError):
    """The update cannot start; the message is shown to the user as is."""


def normalized_remote(url: str) -> str:
    """``https://github.com/A/B.git`` and ``git@github.com:A/B`` both read ``github.com/a/b``."""

    value = url.strip().lower()
    value = re.sub(r"^[a-z+]+://", "", value)
    value = re.sub(r"^[^@/]+@", "", value)
    value = value.replace(":", "/", 1) if "/" not in value.split(":", 1)[0] and ":" in value else value
    return value.removesuffix("/").removesuffix(".git")


def run(command: Sequence[str], cwd: Path, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command), cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False,
        stdin=subprocess.DEVNULL, **_no_window(),
    )


def _no_window() -> dict[str, Any]:
    return {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}


def find_uv(project_dir: Path) -> str | None:
    """The uv the launchers use: next to the app first (Windows bundle), then the usual places."""

    home = Path.home()
    for candidate in (
        project_dir / "uv.exe",
        project_dir / "uv",
        shutil.which("uv"),
        home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv"),
        home / ".cargo" / "bin" / ("uv.exe" if os.name == "nt" else "uv"),
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def availability(project_dir: Path, runner: Runner = run) -> tuple[bool, str]:
    """Whether this installation can update itself, and why not when it cannot."""

    if os.environ.get("PORTFOLIO_SELF_UPDATE", "on").strip().casefold() in {"off", "0", "false", "no"}:
        return False, "Self-update is turned off (PORTFOLIO_SELF_UPDATE)."
    if not (project_dir / ".git").exists():
        return False, "This installation is not a Git clone of the dashboard."
    git = shutil.which("git")
    if not git:
        return False, "Git is not installed."
    try:
        remote = runner([git, "remote", "get-url", "origin"], cwd=project_dir, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False, "Could not read the Git remote."
    if remote.returncode != 0 or normalized_remote(remote.stdout) != OFFICIAL_REPOSITORY:
        return False, "This clone does not track the official GitHub repository."
    if not find_uv(project_dir):
        return False, "uv is not installed."
    return True, ""


def prepare(project_dir: Path, runner: Runner = run) -> dict[str, str]:
    """Fast-forward the clone to GitHub ``main``; returns the commits before and after.

    Refuses, changing nothing, on another branch, with edited tracked files, or
    when the clone has commits GitHub does not.
    """

    git = shutil.which("git") or "git"

    def git_out(*args: str, timeout: float = 120) -> str:
        result = runner([git, *args], cwd=project_dir, timeout=timeout)
        if result.returncode != 0:
            raise UpdateError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()[:300]}")
        return result.stdout.strip()

    branch = git_out("rev-parse", "--abbrev-ref", "HEAD")
    if branch != BRANCH:
        raise UpdateError(f"The clone is on branch {branch!r}, not {BRANCH!r}; update it by hand.")
    if git_out("status", "--porcelain", "--untracked-files=no"):
        raise UpdateError("Files of the dashboard were edited locally; update it by hand.")
    git_out("fetch", "--quiet", "origin", BRANCH, timeout=300)
    before = git_out("rev-parse", "HEAD")
    target = git_out("rev-parse", f"origin/{BRANCH}")
    if before == target:
        raise UpdateError("This installation already has the latest code; restart it to finish the update.")
    ancestor = runner([git, "merge-base", "--is-ancestor", "HEAD", f"origin/{BRANCH}"], cwd=project_dir, timeout=60)
    if ancestor.returncode != 0:
        raise UpdateError("The clone has commits GitHub does not; update it by hand.")
    git_out("merge", "--ff-only", "--quiet", f"origin/{BRANCH}")
    return {"from": before, "to": git_out("rev-parse", "HEAD")}


def status_is_stale(status: dict[str, Any], now: float | None = None) -> bool:
    started = status.get("started_at")
    try:
        started_at = datetime.fromisoformat(str(started)).timestamp()
    except ValueError:
        return True
    return (now if now is not None else time.time()) - started_at > STALE_AFTER_SECONDS


def helper_command(plan: dict[str, Any]) -> list[str]:
    """The helper runs on the base interpreter, which the environment sync never replaces."""

    base = getattr(sys, "_base_executable", "") or sys.executable
    interpreter = base if Path(base).is_file() else sys.executable
    return [interpreter, str(Path(__file__).resolve()), json.dumps(plan)]


def output_paths(log_path: Path) -> tuple[Path, Path]:
    """Where the helper's stray output and the restarted dashboard's output go.

    On Windows a handle passed to a child process writes at its own offset, not at
    the end of the file, so a child sharing the helper's log overwrites the lines
    the helper appends: each process gets its own file instead.
    """

    return log_path.with_suffix(".err"), log_path.with_name(f"{log_path.stem}-dashboard.log")


def start_helper(plan: dict[str, Any], log_path: Path) -> None:
    """Start the helper outside this process, so it outlives the server and its launcher."""

    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = helper_command(plan)
    with output_paths(log_path)[0].open("a", encoding="utf-8") as log:
        if os.name != "nt":
            subprocess.Popen(command, cwd=plan["project_dir"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True)
            return
        # uv runs the server inside a Windows job that is closed with it; the helper
        # leaves the job, or, where the job forbids that, is created by WMI instead.
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen(command, cwd=plan["project_dir"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             creationflags=flags)
            return
        except OSError:
            pass
    line = subprocess.list2cmdline(command).replace("'", "''")
    script = (
        "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
        f"@{{ CommandLine = '{line}'; CurrentDirectory = '{str(plan['project_dir']).replace(chr(39), chr(39) * 2)}' }} | Out-Null"
    )
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                   check=True, capture_output=True, timeout=60, **_no_window())


def write_status(state_dir: Path, value: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    temporary = state_dir / "status.tmp"
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, state_dir / "status.json")


def wait_for_exit(pid: int, timeout: float = EXIT_TIMEOUT_SECONDS) -> None:
    if os.name == "nt":
        import ctypes

        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, pid)  # type: ignore[attr-defined]
        if handle:
            ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout * 1000))  # type: ignore[attr-defined]
            ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        time.sleep(0.2)


def finish(plan: dict[str, Any], runner: Runner = run, launch: Callable[..., Any] | None = None) -> dict[str, Any]:
    """The helper's work once the server is gone: sync, roll back on failure, restart."""

    project_dir = Path(plan["project_dir"])
    state_dir = Path(plan["state_dir"])
    started_at = plan.get("started_at") or datetime.now(UTC).isoformat()
    git = shutil.which("git") or "git"
    sync = [plan["uv"], "sync", "--frozen"]
    result = runner(sync, cwd=project_dir, timeout=SYNC_TIMEOUT_SECONDS)
    if result.returncode == 0:
        status = {"state": "done", "version": plan.get("version", ""), "message": "Update installed.", "started_at": started_at}
    else:
        detail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["uv sync failed"]
        runner([git, "reset", "--keep", plan["from"]], cwd=project_dir, timeout=120)
        runner(sync, cwd=project_dir, timeout=SYNC_TIMEOUT_SECONDS)
        status = {"state": "error", "error": f"Installing the dependencies failed ({detail[0][:200]}); the previous version was restored.",
                  "started_at": started_at}
    write_status(state_dir, status)
    log_line(Path(plan["log"]), f"{status['state']}: {status.get('error') or status.get('message')} Restarting the dashboard.")
    with output_paths(Path(plan["log"]))[1].open("w", encoding="utf-8") as log:
        (launch or _launch)(plan["restart"], cwd=project_dir, log=log)
    return status


def _launch(command: Sequence[str], cwd: Path, log: Any) -> None:
    kwargs: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    }
    subprocess.Popen(list(command), cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)


def log_line(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as log:
        log.write(f"{datetime.now(UTC).isoformat()} {text}\n")


def main(argv: Sequence[str]) -> int:
    plan = json.loads(argv[1])
    log_path = Path(plan["log"])
    log_line(log_path, f"self-update {plan['from'][:7]} -> {plan['to'][:7]}: waiting for the dashboard to exit")
    try:
        wait_for_exit(int(plan["pid"]))
        finish(plan)
    except Exception as exc:  # noqa: BLE001 - the helper has no one else to report to
        log_line(log_path, f"helper failed: {exc!r}")
        write_status(Path(plan["state_dir"]), {"state": "error", "error": f"The update helper failed: {exc}", "started_at": plan.get("started_at")})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
