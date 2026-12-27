#!/usr/bin/env python3
"""Offline tests for ops/deploy.py using temporary git repositories."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import deploy as deploy_mod  # noqa: E402


def git(*args, cwd=None, check=True):
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


class FakeOps:
    def __init__(self, health=None):
        self.restarts = []
        self.health_calls = 0
        self.health = list(health) if health is not None else [True]

    def restart(self, project):
        self.restarts.append(str(project))

    def health_ok(self, project):
        self.health_calls += 1
        if not self.health:
            return False
        return bool(self.health.pop(0) if len(self.health) > 1 else self.health[0])


class DeployOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote.git"
        git("init", "--bare", "-b", "production", str(self.remote))
        self.src = root / "src"
        git("init", "-b", "production", str(self.src))
        git("config", "user.name", "tester", cwd=self.src)
        git("config", "user.email", "tester@example.com", cwd=self.src)
        (self.src / "app.py").write_text("v = 1\n", encoding="utf-8")
        git("add", "app.py", cwd=self.src)
        git("commit", "-m", "base", cwd=self.src)
        git("remote", "add", "origin", str(self.remote), cwd=self.src)
        git("push", "-u", "origin", "production", cwd=self.src)
        self.project = root / "project"
        git("clone", "-b", "production", str(self.remote), str(self.project))
        git("config", "user.name", "tester", cwd=self.project)
        git("config", "user.email", "tester@example.com", cwd=self.project)
        self.state_dir = root / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def head(self, project=None):
        return git("rev-parse", "HEAD", cwd=project or self.project).stdout.strip()

    def push_change(self, name="app.py", content="v = 2\n"):
        (self.src / name).write_text(content, encoding="utf-8")
        git("add", name, cwd=self.src)
        git("commit", "-m", f"update {name}", cwd=self.src)
        git("push", "origin", "production", cwd=self.src)
        return self.head(self.src)

    def deploy(self, ops=None):
        return deploy_mod.deploy_once(
            self.project, remote="origin", branch="production",
            state_dir=self.state_dir, ops=ops or FakeOps(),
            fetch_timeout=20, poll_seconds=0.01, wait_seconds=1)

    def test_initial_baseline_sync_does_not_restart(self):
        ops = FakeOps([True])
        state = self.deploy(ops)
        self.assertEqual(state["last_result"], "baseline_synced")
        self.assertEqual(ops.restarts, [])
        self.assertEqual(state["deployed_sha"], self.head())
        self.assertEqual((self.project / "app.py").read_text(), "v = 1\n")

    def test_fast_forward_deploy_restarts_and_records(self):
        self.deploy(FakeOps([True]))
        new_sha = self.push_change()
        ops = FakeOps([True])
        state = self.deploy(ops)
        self.assertEqual(state["last_result"], "deployed")
        self.assertEqual(state["deployed_sha"], new_sha)
        self.assertEqual(self.head(), new_sha)
        self.assertEqual((self.project / "app.py").read_text(), "v = 2\n")
        self.assertEqual(len(ops.restarts), 1)

    def test_failed_health_rolls_back_and_blocks_retry(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        new_sha = self.push_change()
        ops = FakeOps([False, True])
        state = self.deploy(ops)
        self.assertEqual(state["last_result"], "rolled_back")
        self.assertEqual(state["blocked_sha"], new_sha)
        self.assertEqual(state["deployed_sha"], old_sha)
        self.assertEqual(self.head(), old_sha)
        self.assertEqual((self.project / "app.py").read_text(), "v = 1\n")
        self.assertEqual(len(ops.restarts), 2)
        ops2 = FakeOps([True])
        state2 = self.deploy(ops2)
        self.assertEqual(state2["last_result"],
                         "blocked_previous_failure")
        self.assertEqual(ops2.restarts, [])
        self.assertEqual(self.head(), old_sha)

    def test_dirty_tracked_worktree_blocks_deploy(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        new_sha = self.push_change()
        (self.project / "app.py").write_text("local dirty\n",
                                             encoding="utf-8")
        ops = FakeOps([True])
        state = self.deploy(ops)
        self.assertEqual(state["last_result"], "blocked_dirty_worktree")
        self.assertEqual(self.head(), old_sha)
        self.assertEqual(ops.restarts, [])
        self.assertEqual(state["deployed_sha"], old_sha)
        self.assertNotEqual(new_sha, old_sha)

    def test_non_fast_forward_blocks_deploy(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        git("checkout", "--orphan", "alternative", cwd=self.src)
        git("rm", "-rf", ".", cwd=self.src)
        (self.src / "other.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "other.py", cwd=self.src)
        (self.src / "app.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "app.py", cwd=self.src)
        git("commit", "-m", "unrelated history", cwd=self.src)
        git("push", "--force", "origin", "HEAD:production", cwd=self.src)
        ops = FakeOps([True])
        state = self.deploy(ops)
        self.assertEqual(state["last_result"], "blocked_non_fast_forward")
        self.assertEqual(self.head(), old_sha)
        self.assertEqual(ops.restarts, [])

    def test_fetch_failure_is_recorded_without_restart(self):
        self.deploy(FakeOps([True]))
        git("remote", "set-url", "origin",
            str(Path(self.tmp.name) / "does-not-exist.git"),
            cwd=self.project)
        old_sha = self.head()
        ops = FakeOps([True])
        state = self.deploy(ops)
        self.assertEqual(state["last_result"], "fetch_failed")
        self.assertEqual(state["consecutive_fetch_failures"], 1)
        self.assertEqual(state["fetch_alert"]["state"], "watching")
        self.assertIsNone(state["fetch_alert"]["alerted_at"])
        self.assertEqual(self.head(), old_sha)
        self.assertEqual(ops.restarts, [])

    def _deploy_with_fetch_error(self, error, ops=None):
        with mock.patch.object(deploy_mod, "fetch_branch",
                               return_value=(False, error)):
            return self.deploy(ops or FakeOps([True]))

    def test_single_timeout_counts_without_alert_and_redacts_detail(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        state = self._deploy_with_fetch_error("48.202.248.40:timeout")
        self.assertEqual(state["last_result"], "fetch_failed")
        self.assertEqual(state["consecutive_fetch_failures"], 1)
        self.assertEqual(state["last_error"], "timeout")
        self.assertEqual(state["fetch_alert"]["state"], "watching")
        self.assertEqual(state["fetch_alert"]["failures"], 1)
        self.assertEqual(state["fetch_alert"]["threshold"],
                         deploy_mod.FETCH_ALERT_THRESHOLD)
        self.assertIsNone(state["fetch_alert"]["alerted_at"])
        self.assertEqual(self.head(), old_sha)
        state_text = (self.state_dir / "deploy_state.json").read_text(
            encoding="utf-8")
        history_text = (self.state_dir / "deploy_history.jsonl").read_text(
            encoding="utf-8")
        for text in (state_text, history_text):
            self.assertNotIn("48.202.248.40", text)
            self.assertNotIn("curl", text)
        self.assertIn('"last_error": "timeout"', state_text)

    def test_repeated_timeouts_alert_once_at_threshold_then_recover(self):
        self.deploy(FakeOps([True]))
        ops = FakeOps([True])
        states = []
        for _ in range(deploy_mod.FETCH_ALERT_THRESHOLD - 1):
            states.append(self._deploy_with_fetch_error(
                "48.202.248.40:timeout", ops))
        self.assertTrue(all(item["last_result"] == "fetch_failed"
                            for item in states))
        self.assertTrue(all(item["fetch_alert"]["state"] == "watching"
                            for item in states))
        self.assertTrue(all(item["fetch_alert"]["alerted_at"] is None
                            for item in states))
        threshold_state = self._deploy_with_fetch_error(
            "48.202.248.40:timeout", ops)
        self.assertEqual(threshold_state["consecutive_fetch_failures"],
                         deploy_mod.FETCH_ALERT_THRESHOLD)
        self.assertEqual(threshold_state["fetch_alert"]["state"], "alerted")
        alerted_at = threshold_state["fetch_alert"]["alerted_at"]
        self.assertIsNotNone(alerted_at)
        # Further failures keep counting but must not re-alert.
        later = self._deploy_with_fetch_error(
            "edge.example:timed out", ops)
        self.assertEqual(later["consecutive_fetch_failures"],
                         deploy_mod.FETCH_ALERT_THRESHOLD + 1)
        self.assertEqual(later["fetch_alert"]["state"], "alerted")
        self.assertEqual(later["fetch_alert"]["alerted_at"], alerted_at)
        self.assertEqual(ops.restarts, [])
        text = (self.state_dir / "deploy_state.json").read_text("utf-8")
        self.assertNotIn("48.202.248.40", text)
        self.assertNotIn("edge.example", text)
        # A successful fetch resets the streak and records recovery.
        recovered = self.deploy(ops)
        self.assertEqual(recovered["last_result"], "idle")
        self.assertEqual(recovered["consecutive_fetch_failures"], 0)
        self.assertGreater(recovered["last_success_check_at"], 0)
        self.assertEqual(recovered["fetch_alert"]["state"], "recovered")
        self.assertEqual(
            recovered["fetch_alert"]["recovered_from"],
            deploy_mod.FETCH_ALERT_THRESHOLD + 1)
        self.assertIsNotNone(recovered["fetch_alert"]["recovered_at"])
        self.assertEqual(recovered["last_error"], "")
        # A fresh streak after recovery can alert again once.
        fresh = self._deploy_with_fetch_error("48.202.248.40:timeout", ops)
        self.assertEqual(fresh["consecutive_fetch_failures"], 1)
        self.assertEqual(fresh["fetch_alert"]["state"], "watching")
        self.assertIsNone(fresh["fetch_alert"]["alerted_at"])
        self.assertEqual(ops.restarts, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
