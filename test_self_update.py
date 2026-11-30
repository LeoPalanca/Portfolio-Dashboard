"""A desktop clone installs a release itself: fast-forward, sync, restart, or roll back."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from src.portfolio_dashboard import self_update

GIT = shutil.which("git")
IDENTITY = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run([GIT or "git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                            env={**os.environ, **IDENTITY})
    return result.stdout.strip()


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "--quiet", "-m", f"change {name}")
    return git(repo, "rev-parse", "HEAD")


class Completed:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class RemoteAndAvailabilityTest(unittest.TestCase):
    def test_remote_urls_are_compared_without_their_form(self) -> None:
        for url in ("https://github.com/LeoPalanca/Portfolio-Dashboard.git", "https://github.com/leopalanca/portfolio-dashboard",
                    "git@github.com:LeoPalanca/portfolio-dashboard.git", "ssh://git@github.com/LeoPalanca/Portfolio-Dashboard/"):
            self.assertEqual(self_update.normalized_remote(url), self_update.OFFICIAL_REPOSITORY, url)
        self.assertNotEqual(self_update.normalized_remote("https://github.com/someone/portfolio-dashboard.git"), self_update.OFFICIAL_REPOSITORY)

    @unittest.skipIf(GIT is None, "git is not installed")
    def test_only_a_clone_of_the_official_repository_with_uv_updates_itself(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"PORTFOLIO_SELF_UPDATE": "on"}):
            project = Path(temporary)
            self.assertFalse(self_update.availability(project)[0])  # not a clone
            (project / ".git").mkdir()
            official = lambda *args, **kwargs: Completed(stdout="https://github.com/LeoPalanca/Portfolio-Dashboard.git\n")
            fork = lambda *args, **kwargs: Completed(stdout="https://github.com/someone/fork.git\n")
            self.assertIn("official", self_update.availability(project, runner=fork)[1])
            (project / "uv.exe").write_text("", encoding="utf-8")
            self.assertEqual(self_update.availability(project, runner=official), (True, ""))
            with patch.dict(os.environ, {"PORTFOLIO_SELF_UPDATE": "off"}):
                self.assertFalse(self_update.availability(project, runner=official)[0])


@unittest.skipIf(GIT is None, "git is not installed")
class PrepareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.origin, self.work, self.clone = root / "origin.git", root / "work", root / "clone"
        git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        git(root, "clone", "--quiet", str(self.origin), str(self.work))
        git(self.work, "checkout", "--quiet", "-b", "main")
        self.first = commit(self.work, "app.py", "one\n")
        git(self.work, "push", "--quiet", "origin", "main")
        git(root, "clone", "--quiet", str(self.origin), str(self.clone))
        (self.clone / "private-data").mkdir()  # untracked data stays as it is
        (self.clone / "private-data" / "ledger.db").write_text("data", encoding="utf-8")

    def tearDown(self) -> None:
        self.directory.cleanup()

    def release(self) -> str:
        head = commit(self.work, "app.py", "two\n")
        git(self.work, "push", "--quiet", "origin", "main")
        return head

    def test_the_clone_moves_forward_to_the_release(self) -> None:
        latest = self.release()
        self.assertEqual(self_update.prepare(self.clone), {"from": self.first, "to": latest})
        self.assertEqual((self.clone / "app.py").read_text(encoding="utf-8"), "two\n")
        self.assertEqual((self.clone / "private-data" / "ledger.db").read_text(encoding="utf-8"), "data")

    def test_it_refuses_and_changes_nothing_when_the_clone_is_not_plain(self) -> None:
        with self.assertRaisesRegex(self_update.UpdateError, "already has the latest code"):
            self_update.prepare(self.clone)
        self.release()
        (self.clone / "app.py").write_text("edited\n", encoding="utf-8")
        with self.assertRaisesRegex(self_update.UpdateError, "edited locally"):
            self_update.prepare(self.clone)
        git(self.clone, "checkout", "--quiet", "--", "app.py")
        commit(self.clone, "local.txt", "mine\n")
        with self.assertRaisesRegex(self_update.UpdateError, "commits GitHub does not"):
            self_update.prepare(self.clone)
        git(self.clone, "checkout", "--quiet", "-b", "experiment")
        with self.assertRaisesRegex(self_update.UpdateError, "branch 'experiment'"):
            self_update.prepare(self.clone)


class FinishTest(unittest.TestCase):
    def plan(self, root: Path) -> dict:
        return {"project_dir": str(root), "state_dir": str(root / "update"), "uv": "uv", "from": "a" * 40, "to": "b" * 40,
                "version": "9.9.9", "log": str(root / "self-update.log"), "restart": ["python", "app.py"], "started_at": "2026-01-01T00:00:00+00:00"}

    def test_a_synced_environment_restarts_on_the_new_code(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root, calls, launched = Path(temporary), [], []
            status = self_update.finish(self.plan(root), runner=lambda command, **kwargs: calls.append(command) or Completed(),
                                        launch=lambda command, **kwargs: launched.append(command))
            self.assertEqual(status["state"], "done")
            self.assertEqual(calls, [["uv", "sync", "--frozen"]])
            self.assertEqual(launched, [["python", "app.py"]])
            self.assertEqual(json.loads((root / "update" / "status.json").read_text())["state"], "done")

    def test_a_failed_sync_goes_back_to_the_previous_version_and_still_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root, calls, launched = Path(temporary), [], []

            def runner(command, **kwargs):
                calls.append(command)
                return Completed(returncode=1, stderr="error: no network") if len(calls) == 1 else Completed()

            status = self_update.finish(self.plan(root), runner=runner, launch=lambda command, **kwargs: launched.append(command))
            self.assertEqual(status["state"], "error")
            self.assertIn("no network", status["error"])
            self.assertEqual(calls[1][1:], ["reset", "--keep", "a" * 40])
            self.assertEqual(calls[2], ["uv", "sync", "--frozen"])
            self.assertEqual(launched, [["python", "app.py"]])

    @unittest.skipIf(os.name == "nt", "uses a POSIX shell script as uv")
    def test_the_helper_runs_on_its_own_and_restarts_the_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            uv = root / "uv"
            uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            uv.chmod(0o755)
            marker = root / "restarted"
            plan = {**self.plan(root), "uv": str(uv), "pid": 2**22 + 7,  # no such process
                    "restart": [sys.executable, "-c", f"print('dashboard up'); open({str(marker)!r}, 'w').write('ok')"]}
            subprocess.run(self_update.helper_command(plan), check=True, timeout=60)
            for _ in range(100):
                if marker.exists():
                    break
                subprocess.run([sys.executable, "-c", "import time; time.sleep(0.05)"], check=True)
            self.assertEqual(marker.read_text(encoding="utf-8"), "ok")
            self.assertEqual(json.loads((root / "update" / "status.json").read_text())["state"], "done")
            self.assertIn("done: Update installed.", (root / "self-update.log").read_text(encoding="utf-8"))
            # The restarted dashboard writes to its own file, never over the helper's lines.
            self.assertEqual((root / "self-update-dashboard.log").read_text(encoding="utf-8"), "dashboard up\n")


class DesktopUpdateRouteTest(unittest.TestCase):
    def test_the_button_installs_on_a_desktop_clone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            started: list[dict] = []
            with (
                patch.object(app, "UPDATE_STATE_DIR", Path(temporary)),
                patch.object(app, "update_release_status", return_value={"available": True, "latest_version": "9.9.9"}),
                patch.object(app, "desktop_update_availability", return_value=(True, "")),
                patch.object(app.self_update, "prepare", return_value={"from": "a" * 40, "to": "b" * 40}),
                patch.object(app.self_update, "start_helper", side_effect=lambda plan, log: started.append(plan)),
                patch.object(app, "exit_for_update") as leave,
            ):
                client = app.app.test_client()
                self.assertTrue(client.get("/api/update").get_json()["can_install"])
                self.assertEqual(client.post("/api/update").status_code, 403)  # still needs the page token
                response = client.post("/api/update", headers={"X-Update-Token": app._UPDATE_TOKEN})
                self.assertEqual(response.status_code, 202)
                leave.assert_called_once()
                (plan,) = started
                self.assertEqual((plan["from"], plan["to"], plan["pid"], plan["restart"][0]), ("a" * 40, "b" * 40, os.getpid(), sys.executable))
                self.assertEqual(app.update_job_status()["state"], "running")
                # A second click while it runs is refused; a stale run no longer blocks.
                self.assertEqual(client.post("/api/update", headers={"X-Update-Token": app._UPDATE_TOKEN}).status_code, 409)
                app.write_update_job_status({"state": "running", "started_at": "2020-01-01T00:00:00+00:00"})
                self.assertEqual(client.post("/api/update", headers={"X-Update-Token": app._UPDATE_TOKEN}).status_code, 202)

    def test_a_refusal_is_shown_and_nothing_restarts(self) -> None:
        refusal = app.self_update.UpdateError("Files of the dashboard were edited locally.")
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(app, "update_release_status", return_value={"available": True, "latest_version": "9.9.9"}),
            patch.object(app, "desktop_update_availability", return_value=(True, "")),
            patch.object(app.self_update, "prepare", side_effect=refusal),
            patch.object(app, "exit_for_update") as leave,
        ):
            with patch.object(app, "UPDATE_STATE_DIR", Path(temporary)):
                response = app.app.test_client().post("/api/update", headers={"X-Update-Token": app._UPDATE_TOKEN})
            self.assertEqual((response.status_code, response.get_json()["error"]), (409, "Files of the dashboard were edited locally."))
            leave.assert_not_called()

    def test_without_a_clone_the_reason_is_given(self) -> None:
        with patch.object(app, "desktop_update_availability", return_value=(False, "uv is not installed.")), \
                patch.object(app, "update_release_status", return_value={"available": True, "latest_version": "9.9.9"}):
            body = app.app.test_client().get("/api/update").get_json()
            self.assertEqual((body["can_install"], body["install_note"]), (False, "uv is not installed."))


if __name__ == "__main__":
    unittest.main()
