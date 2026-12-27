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
        self.ops_dir = root / "ops-install"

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

    def _ops_text(self, version):
        return {
            "deploy.py": f"# deploy v{version}\nVERSION = {version!r}\n",
            "self_heal.py": f"# heal v{version}\nVERSION = {version!r}\n",
            "autonomy_check.py": (
                f"# check v{version}\nVERSION = {version!r}\n"),
            "autonomy_dispatch.py": (
                f"# dispatch v{version}\nVERSION = {version!r}\n"),
        }

    def write_ops(self, project, version):
        ops_dir = Path(project) / "ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        for name, text in self._ops_text(version).items():
            (ops_dir / name).write_text(text, encoding="utf-8")

    def push_ops(self, version):
        self.write_ops(self.src, version)
        git("add", "ops", cwd=self.src)
        git("commit", "-m", f"ops {version}", cwd=self.src)
        git("push", "origin", "production", cwd=self.src)
        return self.head(self.src)

    def deploy(self, ops=None):
        return deploy_mod.deploy_once(
            self.project, remote="origin", branch="production",
            state_dir=self.state_dir, ops=ops or FakeOps(),
            fetch_timeout=20, poll_seconds=0.01, wait_seconds=1,
            ops_install_dir=self.ops_dir)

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

    def test_deploy_syncs_ops_runtime_and_records_digest(self):
        self.push_ops("1")
        state = self.deploy(FakeOps([True]))
        self.assertEqual(state["last_result"], "deployed")
        sync = state["ops_sync"]
        self.assertEqual(sync["state"], "updated")
        self.assertEqual(sync["files"], 4)
        self.assertEqual(sync["changed"], 4)
        self.assertTrue(sync["drift_detected"])
        self.assertEqual(sync["source_digest"], sync["installed_digest"])
        self.assertTrue(sync["source_digest"])
        self.assertEqual(sync["error"], "")
        for name, text in self._ops_text("1").items():
            self.assertEqual((self.ops_dir / name).read_text(
                encoding="utf-8"), text)
            self.assertTrue((self.ops_dir / name).stat().st_mode & 0o100)
        state_text = (self.state_dir / "deploy_state.json").read_text(
            encoding="utf-8")
        self.assertNotIn("# deploy v1", state_text)
        self.assertNotIn(str(self.ops_dir), state_text)
        history = (self.state_dir / "deploy_history.jsonl").read_text(
            encoding="utf-8").strip().splitlines()
        self.assertEqual(json.loads(history[-1])["ops_sync"], "updated")
        # Idle check with matching copies is a no-op.
        idle = self.deploy(FakeOps([True]))
        self.assertEqual(idle["last_result"], "idle")
        self.assertEqual(idle["ops_sync"]["state"], "synced")
        self.assertEqual(idle["ops_sync"]["changed"], 0)
        self.assertFalse(idle["ops_sync"]["drift_detected"])

    def test_ops_drift_is_repaired_on_idle_check(self):
        self.push_ops("1")
        self.deploy(FakeOps([True]))
        drifted = self.ops_dir / "self_heal.py"
        drifted.write_text("# stale copy\n", encoding="utf-8")
        state = self.deploy(FakeOps([True]))
        self.assertEqual(state["last_result"], "idle")
        self.assertEqual(state["ops_sync"]["state"], "updated")
        self.assertTrue(state["ops_sync"]["drift_detected"])
        self.assertEqual(state["ops_sync"]["changed"], 1)
        self.assertEqual(drifted.read_text(encoding="utf-8"),
                         self._ops_text("1")["self_heal.py"])

    def test_ops_sync_missing_source_does_not_touch_install_dir(self):
        self.deploy(FakeOps([True]))
        state = self.deploy(FakeOps([True]))
        self.assertEqual(state["last_result"], "idle")
        self.assertEqual(state["ops_sync"]["state"], "missing_source")
        self.assertEqual(state["ops_sync"]["error"], "source_missing")
        self.assertFalse(self.ops_dir.exists())

    def test_ops_sync_failure_rolls_back_and_keeps_deployment(self):
        self.push_ops("1")
        self.deploy(FakeOps([True]))
        self.push_ops("2")
        staged = Path(self.tmp.name) / "ops-v2"
        self.write_ops(staged, "2")
        real_replace = deploy_mod.os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("injected write failure")
            return real_replace(src, dst)

        with mock.patch.object(deploy_mod.os, "replace",
                               side_effect=flaky_replace):
            result = deploy_mod.sync_ops_runtime(
                staged, self.ops_dir, now=123.0)
        self.assertEqual(result["state"], "rolled_back")
        self.assertEqual(result["error"], "write_failed")
        self.assertTrue(result["drift_detected"])
        for name, text in self._ops_text("1").items():
            self.assertEqual((self.ops_dir / name).read_text(
                encoding="utf-8"), text)
        self.assertEqual(list(self.ops_dir.glob(".*")), [])
        # A failing sync never downgrades a successful business deploy.
        with mock.patch.object(deploy_mod, "sync_ops_runtime",
                               return_value={
                                   "state": "failed", "changed": 0,
                                   "files": 4, "drift_detected": False,
                                   "source_digest": "", "installed_digest": "",
                                   "error": "write_failed"}):
            state = self.deploy(FakeOps([True]))
        self.assertEqual(state["last_result"], "deployed")
        self.assertEqual(state["ops_sync"]["state"], "failed")
        self.assertEqual(state["ops_sync"]["error"], "write_failed")


if __name__ == "__main__":
    unittest.main(verbosity=1)
