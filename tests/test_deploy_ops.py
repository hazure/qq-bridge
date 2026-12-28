#!/usr/bin/env python3
"""Offline tests for ops/deploy.py using temporary git repositories."""
import base64
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import autonomy_check, deploy as deploy_mod  # noqa: E402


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


class FakeApiResponse:
    def __init__(self, payload, status=200):
        self._data = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, limit=-1):
        if limit is None or limit < 0:
            return self._data
        return self._data[:limit]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class DeployOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "isolated-home"
        self.home.mkdir()
        self.home_env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
        })
        self.home_env.start()
        self.addCleanup(self.home_env.stop)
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

    def _git_bytes(self, *args, cwd=None):
        proc = subprocess.run(
            ["git", *args], cwd=str(cwd or self.src),
            capture_output=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr.decode("utf-8", "replace"))
        return proc.stdout

    def _set_github_remote(self):
        git("remote", "set-url", "origin",
            "https://github.com/hazure/qq-bridge.git", cwd=self.project)

    @staticmethod
    def _timeout_fetch(project, remote, branch, timeout, state_dir=None,
                       diagnostics=None):
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "attempts": 1,
                "failed_attempts": 1,
                "configured_candidates": 1,
                "error_kind": "timeout",
            })
        return False, "timeout"

    def _prime_fetch_failures(self, count):
        states = []
        with mock.patch.object(deploy_mod, "fetch_branch",
                               side_effect=self._timeout_fetch):
            for _ in range(count):
                states.append(self.deploy(FakeOps([True])))
        return states

    def _identity_json(self, line_bytes):
        text = line_bytes.decode("utf-8")
        _role, rest = text.split(" ", 1)
        name_part, rest = rest.split("<", 1)
        email, date_part = rest.split(">", 1)
        stamp, tz = date_part.strip().split()
        sign = 1 if tz[0] == "+" else -1
        hours = int(tz[1:3])
        minutes = int(tz[3:5])
        offset = datetime.timedelta(
            seconds=sign * (hours * 3600 + minutes * 60))
        moment = datetime.datetime.fromtimestamp(
            int(stamp), tz=datetime.timezone(offset))
        return {
            "name": name_part.strip(),
            "email": email.strip(),
            "date": moment.isoformat(timespec="seconds"),
        }

    def _api_payloads(self, base, target, signed=None):
        signed = signed or {}
        payloads = {
            "/repos/hazure/qq-bridge/git/ref/heads/production": {
                "ref": "refs/heads/production",
                "object": {"sha": target, "type": "commit"},
            },
        }
        added_trees = set()

        def add_tree(tree_sha):
            if tree_sha in added_trees:
                return
            added_trees.add(tree_sha)
            raw_entries = self._git_bytes("ls-tree", "-z", tree_sha)
            entries = []
            for item in raw_entries.split(b"\0"):
                if not item:
                    continue
                meta, name = item.split(b"\t", 1)
                mode, kind, obj_sha = meta.decode("ascii").split()
                entries.append({
                    "path": name.decode("utf-8"),
                    "mode": mode,
                    "type": kind,
                    "sha": obj_sha,
                })
                if kind == "tree":
                    add_tree(obj_sha)
                elif kind == "blob":
                    blob = self._git_bytes("cat-file", "blob", obj_sha)
                    payloads[
                        f"/repos/hazure/qq-bridge/git/blobs/{obj_sha}"] = {
                        "sha": obj_sha,
                        "encoding": "base64",
                        "content": base64.b64encode(blob).decode("ascii"),
                        "size": len(blob),
                    }
            payloads[f"/repos/hazure/qq-bridge/git/trees/{tree_sha}"] = {
                "sha": tree_sha,
                "tree": entries,
                "truncated": False,
            }

        def add_commit(sha):
            raw = self._git_bytes("cat-file", "commit", sha)
            header_block, _sep, message = raw.partition(b"\n\n")
            filtered = []
            skip_continuation = False
            for line in header_block.split(b"\n"):
                if line.startswith(b"gpgsig "):
                    skip_continuation = True
                    continue
                if skip_continuation and line.startswith(b" "):
                    continue
                skip_continuation = False
                filtered.append(line)
            tree_sha = ""
            parents = []
            author_line = b""
            committer_line = b""
            for line in filtered:
                if line.startswith(b"tree "):
                    tree_sha = line[5:].decode("ascii")
                elif line.startswith(b"parent "):
                    parents.append(line[7:].decode("ascii"))
                elif line.startswith(b"author "):
                    author_line = line
                elif line.startswith(b"committer "):
                    committer_line = line
            add_tree(tree_sha)
            payload = {
                "sha": sha,
                "tree": {"sha": tree_sha},
                "parents": [{"sha": parent} for parent in parents],
                "author": self._identity_json(author_line),
                "committer": self._identity_json(committer_line),
                "message": message.decode("utf-8"),
                "verification": {"verified": False},
            }
            if sha in signed:
                payload["verification"] = {
                    "verified": True,
                    "payload": (
                        b"\n".join(filtered) + b"\n\n" + message
                    ).decode("utf-8"),
                    "signature": signed[sha],
                }
            payloads[
                f"/repos/hazure/qq-bridge/git/commits/{sha}"] = payload

        if target != base:
            revs = self._git_bytes(
                "rev-list", "--reverse", f"{base}..{target}").decode().split()
            payloads[
                f"/repos/hazure/qq-bridge/compare/{base}...{target}"] = {
                "status": "ahead",
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": base},
                "total_commits": len(revs),
                "commits": [{"sha": sha} for sha in revs],
            }
            for sha in revs:
                add_commit(sha)
        return payloads

    @staticmethod
    def _api_urlopen(payloads, calls):
        def fake_urlopen(request, timeout=None):
            url = request.full_url
            calls.append(url)
            path = urllib.parse.urlsplit(url).path
            if path not in payloads:
                raise AssertionError(f"unexpected API path: {path}")
            return FakeApiResponse(payloads[path])
        return fake_urlopen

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

    def test_deploy_records_sanitized_fetch_edge_metadata(self):
        def fake_fetch(project, remote, branch, timeout, state_dir=None,
                       diagnostics=None):
            diagnostics.update({
                "attempts": 2,
                "failed_attempts": 1,
                "configured_candidates": 1,
                "fresh_discovery": True,
                "cache_preserved": True,
                "resolve_refresh": "partial",
                "resolve_refresh_reason": "config_lock",
                "resolve_local": "updated",
                "resolve_global": "skipped_lock",
                "error_kind": "timeout",
                "raw_ip": "203.0.113.2",
            })
            return False, "timeout"

        with mock.patch.object(deploy_mod, "fetch_branch",
                               side_effect=fake_fetch):
            state = self.deploy()
        self.assertEqual(state["last_result"], "fetch_failed")
        self.assertEqual(state["last_error"], "timeout")
        edge = state["fetch_edge"]
        self.assertEqual(edge["attempts"], 2)
        self.assertEqual(edge["failed_attempts"], 1)
        self.assertTrue(edge["fresh_discovery"])
        self.assertTrue(edge["cache_preserved"])
        self.assertEqual(edge["resolve_refresh"], "partial")
        self.assertEqual(edge["resolve_refresh_reason"], "config_lock")
        self.assertEqual(edge["resolve_global"], "skipped_lock")
        self.assertEqual(edge["error_kind"], "timeout")
        self.assertNotIn("raw_ip", edge)
        state_text = (self.state_dir / "deploy_state.json").read_text(
            encoding="utf-8")
        history_text = (self.state_dir / "deploy_history.jsonl").read_text(
            encoding="utf-8")
        for text in (state_text, history_text):
            self.assertNotIn("203.0.113.2", text)
        history = json.loads(history_text.strip().splitlines()[-1])
        self.assertEqual(history["fetch_edge"]["attempts"], 2)
        cleaned = deploy_mod._sanitize_fetch_diagnostics({
            "attempts": -1, "resolve_refresh": "unexpected",
            "resolve_local": "updated", "error_kind": "curloptResolve=ip",
            "resolve_global": "203.0.113.2",
        })
        self.assertEqual(cleaned["attempts"], 0)
        self.assertEqual(cleaned["resolve_refresh"], "")
        self.assertEqual(cleaned["resolve_local"], "updated")
        self.assertEqual(cleaned["error_kind"], "")
        self.assertEqual(cleaned["resolve_global"], "")

    def test_api_fallback_only_triggers_at_threshold_and_deploys(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        self.push_change(content="v = 2\n")
        (self.src / "sub").mkdir(exist_ok=True)
        (self.src / "sub" / "note.txt").write_text(
            "nested-content\n", encoding="utf-8")
        git("add", "sub/note.txt", cwd=self.src)
        git("commit", "-m", "add nested note", cwd=self.src)
        git("push", "origin", "production", cwd=self.src)
        target = self.head(self.src)
        self._set_github_remote()
        payloads = self._api_payloads(old_sha, target)
        calls = []
        env = {"GH_TOKEN": "test-secret-token-value"}
        with mock.patch.dict(os.environ, env), mock.patch.object(
                deploy_mod, "fetch_branch",
                side_effect=self._timeout_fetch), mock.patch.object(
                deploy_mod.urllib.request, "urlopen",
                side_effect=self._api_urlopen(payloads, calls)):
            first = self.deploy(FakeOps([True]))
            second = self.deploy(FakeOps([True]))
            self.assertEqual(first["last_result"], "fetch_failed")
            self.assertEqual(second["last_result"], "fetch_failed")
            self.assertEqual(calls, [])
            self.assertFalse(first["fetch_edge"]["api_fallback_used"])
            self.assertEqual(first["fetch_edge"]["api_requests"], 0)
            self.assertEqual(self.head(), old_sha)
            ops = FakeOps([True])
            third = self.deploy(ops)
        self.assertEqual(third["last_result"], "deployed")
        self.assertEqual(third["deployed_sha"], target)
        self.assertEqual(self.head(), target)
        self.assertEqual((self.project / "app.py").read_text(), "v = 2\n")
        self.assertEqual(
            (self.project / "sub" / "note.txt").read_text(),
            "nested-content\n")
        self.assertEqual(len(ops.restarts), 1)
        self.assertEqual(third["consecutive_fetch_failures"], 0)
        self.assertEqual(third["fetch_alert"]["state"], "recovered")
        self.assertEqual(third["fetch_alert"]["recovered_from"], 2)
        edge = third["fetch_edge"]
        self.assertTrue(edge["api_fallback_used"])
        self.assertEqual(edge["fetch_source"], "github_api")
        self.assertEqual(edge["api_result"], "objects_fetched")
        self.assertEqual(edge["error_kind"], "")
        self.assertGreater(edge["api_requests"], 0)
        self.assertGreater(edge["api_objects"], 0)
        self.assertEqual(edge["api_requests"], len(calls))
        for path in (
                self.state_dir / "deploy_state.json",
                self.state_dir / "deploy_history.jsonl"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("test-secret-token-value", text)
            self.assertNotIn("api.github.com", text)
            self.assertNotIn("/repos/", text)
            self.assertNotIn("hazure/qq-bridge", text)
            self.assertNotIn("v = 2", text)
            self.assertNotIn("nested-content", text)

    def test_api_fallback_unchanged_ref_recovers_fetch_alert(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        self._set_github_remote()
        payloads = self._api_payloads(old_sha, old_sha)
        self._prime_fetch_failures(2)
        calls = []
        ops = FakeOps([True])
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), \
                mock.patch.object(deploy_mod, "fetch_branch",
                                  side_effect=self._timeout_fetch), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=self._api_urlopen(payloads, calls)):
            state = self.deploy(ops)
        self.assertEqual(state["last_result"], "idle")
        self.assertEqual(state["deployed_sha"], old_sha)
        self.assertEqual(self.head(), old_sha)
        self.assertEqual(ops.restarts, [])
        self.assertEqual(state["consecutive_fetch_failures"], 0)
        self.assertEqual(state["fetch_alert"]["state"], "recovered")
        self.assertEqual(state["fetch_alert"]["recovered_from"], 2)
        edge = state["fetch_edge"]
        self.assertTrue(edge["api_fallback_used"])
        self.assertEqual(edge["fetch_source"], "github_api")
        self.assertEqual(edge["api_result"], "ref_unchanged")
        self.assertEqual(edge["api_requests"], 1)
        self.assertEqual(len(calls), 1)

    def test_api_fallback_deploy_failure_rolls_back_and_blocks(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        target = self.push_change(content="v = 2\n")
        self._set_github_remote()
        payloads = self._api_payloads(old_sha, target)
        self._prime_fetch_failures(2)
        calls = []
        ops = FakeOps([False, True])
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), \
                mock.patch.object(deploy_mod, "fetch_branch",
                                  side_effect=self._timeout_fetch), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=self._api_urlopen(payloads, calls)):
            state = self.deploy(ops)
        self.assertEqual(state["last_result"], "rolled_back")
        self.assertEqual(state["blocked_sha"], target)
        self.assertEqual(state["deployed_sha"], old_sha)
        self.assertEqual(self.head(), old_sha)
        self.assertEqual((self.project / "app.py").read_text(), "v = 1\n")
        self.assertEqual(len(ops.restarts), 2)
        self.assertTrue(state["rollback_healthy"])
        self.assertIn("health_check_failed", state["last_error"])
        self.assertEqual(state["fetch_edge"]["api_result"], "objects_fetched")

    def test_api_fallback_tampered_blob_rejected_without_overwrite(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        target = self.push_change(content="v = 2\n")
        self._set_github_remote()
        payloads = self._api_payloads(old_sha, target)
        blob_path = next(
            path for path in payloads if "/git/blobs/" in path)
        tampered = b"tampered-blob-content\n"
        payloads[blob_path] = dict(
            payloads[blob_path],
            content=base64.b64encode(tampered).decode("ascii"),
            size=len(tampered))
        self._prime_fetch_failures(2)
        remote_ref = "refs/remotes/origin/production"
        ref_before = git("rev-parse", remote_ref, cwd=self.project).stdout.strip()
        calls = []
        ops = FakeOps([True])
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), \
                mock.patch.object(deploy_mod, "fetch_branch",
                                  side_effect=self._timeout_fetch), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=self._api_urlopen(payloads, calls)):
            state = self.deploy(ops)
        self.assertEqual(state["last_result"], "fetch_failed")
        self.assertEqual(state["last_error"], "timeout")
        self.assertEqual(self.head(), old_sha)
        self.assertEqual((self.project / "app.py").read_text(), "v = 1\n")
        self.assertEqual(
            git("rev-parse", remote_ref, cwd=self.project).stdout.strip(),
            ref_before)
        self.assertEqual(ops.restarts, [])
        self.assertEqual(state["consecutive_fetch_failures"], 3)
        self.assertEqual(state["fetch_alert"]["state"], "alerted")
        edge = state["fetch_edge"]
        self.assertTrue(edge["api_fallback_used"])
        self.assertEqual(edge["api_result"], "object_mismatch")
        self.assertEqual(edge["api_objects"], 0)
        for path in (
                self.state_dir / "deploy_state.json",
                self.state_dir / "deploy_history.jsonl"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("test-token", text)
            self.assertNotIn("api.github.com", text)
            self.assertNotIn("tampered-blob-content", text)

    def test_api_fallback_reconstructs_signed_commit(self):
        self.deploy(FakeOps([True]))
        old_sha = self.head()
        self._set_github_remote()
        tree_sha = git(
            "rev-parse", f"{old_sha}^{{tree}}",
            cwd=self.project).stdout.strip()
        message = b"signed api fallback\n"
        signature = (
            "-----BEGIN PGP SIGNATURE-----\n"
            "FAKEBODY\n"
            "-----END PGP SIGNATURE-----\n")
        headers = (
            f"tree {tree_sha}\n"
            f"parent {old_sha}\n"
            "author tester <tester@example.com> 1700000000 +0000\n"
            "committer tester <tester@example.com> 1700000000 +0000").encode()
        gpgsig = ("gpgsig " + signature.replace("\n", "\n ")).encode()
        raw_commit = headers + b"\n" + gpgsig + b"\n\n" + message
        written = subprocess.run(
            ["git", "-C", str(self.src), "hash-object", "-t", "commit", "-w",
             "--stdin"],
            input=raw_commit, capture_output=True, check=True)
        signed_sha = written.stdout.decode("ascii").strip()
        payloads = self._api_payloads(
            old_sha, signed_sha, signed={signed_sha: signature})
        calls = []
        diag = {}
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=self._api_urlopen(payloads, calls)):
            ok, error = deploy_mod.fetch_via_github_api(
                self.project, "origin", "production", timeout=2,
                diagnostics=diag)
        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertEqual(diag["fetch_source"], "github_api")
        self.assertEqual(diag["api_result"], "objects_fetched")
        self.assertTrue(diag["api_fallback_used"])
        self.assertEqual(diag["api_objects"], 1)
        self.assertEqual(
            git("rev-parse", "refs/remotes/origin/production",
                cwd=self.project).stdout.strip(),
            signed_sha)
        self.assertEqual(self.head(), old_sha)
        self.assertEqual((self.project / "app.py").read_text(), "v = 1\n")

    def test_fetch_via_github_api_rejects_non_fast_forward_and_sanitizes_errors(self):
        self._set_github_remote()
        base = self.head()
        target = "b" * 40
        payloads = {
            "/repos/hazure/qq-bridge/git/ref/heads/production": {
                "ref": "refs/heads/production",
                "object": {"sha": target, "type": "commit"},
            },
            f"/repos/hazure/qq-bridge/compare/{base}...{target}": {
                "status": "diverged",
            },
        }
        diag = {}
        calls = []
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=self._api_urlopen(payloads, calls)):
            ok, error = deploy_mod.fetch_via_github_api(
                self.project, "origin", "production", timeout=2,
                diagnostics=diag)
        self.assertFalse(ok)
        self.assertEqual(error, "not_fast_forward")
        self.assertEqual(diag["api_result"], "not_fast_forward")
        self.assertEqual(diag["fetch_source"], "")
        self.assertEqual(
            git("rev-parse", "refs/remotes/origin/production",
                cwd=self.project).stdout.strip(),
            base)

        diag = {}

        def raise_rate_limit(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 403, "Forbidden",
                {"x-ratelimit-remaining": "0"}, io.BytesIO())

        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=raise_rate_limit):
            ok, error = deploy_mod.fetch_via_github_api(
                self.project, "origin", "production", timeout=2,
                diagnostics=diag)
        self.assertFalse(ok)
        self.assertEqual(error, "rate_limit")
        self.assertEqual(diag["api_result"], "rate_limit")
        diag_text = json.dumps(diag)
        for forbidden in ("test-token", "api.github.com", "hazure/qq-bridge",
                          "Forbidden"):
            self.assertNotIn(forbidden, diag_text)

        diag = {}
        with mock.patch.object(deploy_mod, "_github_api_token",
                               return_value=""), \
                mock.patch.object(deploy_mod.urllib.request, "urlopen",
                                  side_effect=AssertionError("unexpected")):
            ok, error = deploy_mod.fetch_via_github_api(
                self.project, "origin", "production", timeout=2,
                diagnostics=diag)
        self.assertFalse(ok)
        self.assertEqual(error, "auth")
        self.assertEqual(diag["api_result"], "auth")

    def test_probe_github_edge_checks_git_endpoint_and_status(self):
        raw = mock.MagicMock()
        conn = mock.MagicMock()
        with mock.patch.object(
                deploy_mod.socket, "create_connection",
                return_value=raw) as connect, \
             mock.patch.object(
                deploy_mod._EDGE_SSL_CONTEXT, "wrap_socket",
                return_value=conn) as wrap:
            conn.recv.return_value = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/x-git-upload-pack-advertisement\r\n\r\n")
            self.assertTrue(deploy_mod._probe_github_edge(
                "20.205.243.166", timeout=1.5,
                repo_path="hazure/qq-bridge"))
            connect.assert_called_once_with(("20.205.243.166", 443),
                                            timeout=1.5)
            wrap.assert_called_once_with(raw, server_hostname="github.com")
            sent = conn.sendall.call_args[0][0]
            self.assertIn(
                b"GET /hazure/qq-bridge.git/info/refs?service=git-upload-pack HTTP/1.0",
                sent)
            self.assertIn(b"Host: github.com", sent)
            self.assertNotIn(b"HEAD /", sent)

            conn.reset_mock()
            conn.recv.return_value = b"HTTP/1.1 401 Unauthorized\r\n\r\n"
            self.assertTrue(deploy_mod._probe_github_edge(
                "20.205.243.166", repo_path="hazure/qq-bridge"))
            conn.reset_mock()
            conn.recv.return_value = b"HTTP/1.1 404 Not Found\r\n\r\n"
            self.assertFalse(deploy_mod._probe_github_edge(
                "20.205.243.166", repo_path="hazure/qq-bridge"))
            conn.reset_mock()
            conn.recv.return_value = b"HTTP/1.1 200 OK\r\n\r\n"
            self.assertTrue(deploy_mod._probe_github_edge(
                "20.205.243.166"))
        self.assertFalse(deploy_mod._probe_github_edge(
            "not-an-ip", repo_path="hazure/qq-bridge"))
        with mock.patch.object(
                deploy_mod.socket, "create_connection",
                side_effect=TimeoutError("timed out")):
            self.assertFalse(deploy_mod._probe_github_edge(
                "20.205.243.166", repo_path="hazure/qq-bridge"))

    def test_github_repo_path_and_remember_replace_all(self):
        self.assertEqual(
            deploy_mod._github_repo_path(
                "https://github.com/hazure/qq-bridge.git"),
            "hazure/qq-bridge")
        self.assertEqual(
            deploy_mod._github_repo_path(
                "https://github.com/hazure/qq-bridge?x=1"),
            "hazure/qq-bridge")
        for bad in ("https://gitlab.com/a/b", "https://github.com/a",
                    "https://github.com/a/b/c", "https://github.com/../x",
                    "https://github.com/a/b c"):
            self.assertEqual(deploy_mod._github_repo_path(bad), "")
        with mock.patch.object(deploy_mod.subprocess, "run") as run:
            deploy_mod._remember_github_ip(
                Path("/tmp/project"), "203.0.113.2")
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(len(commands), 2)
            self.assertIn("--local", commands[0])
            self.assertIn("--replace-all", commands[0])
            self.assertIn("--global", commands[1])
            self.assertIn("--replace-all", commands[1])
            for command in commands:
                self.assertEqual(command[-2], "http.curloptResolve")
                self.assertEqual(command[-1],
                                 "github.com:443:203.0.113.2")
        with mock.patch.object(deploy_mod.subprocess, "run") as run:
            deploy_mod._remember_github_ip(Path("/tmp/project"), "bad")
            run.assert_not_called()

    def test_discover_probes_git_endpoint_and_caches_only_verified(self):
        state_dir = Path(self.tmp.name) / "edge-state"
        meta = {
            "web": ["198.51.100.0/28"],
            "git": ["203.0.113.0/28"],
        }

        calls = []

        def fake_probe(ip, timeout=None, repo_path=""):
            calls.append((ip, timeout, repo_path))
            return ip in ("203.0.113.2", "198.51.100.1")

        with mock.patch.object(
                deploy_mod.urllib.request, "urlopen",
                return_value=io.BytesIO(json.dumps(meta).encode())), \
             mock.patch.object(deploy_mod, "_probe_github_edge",
                               side_effect=fake_probe):
            working = deploy_mod.discover_github_ips(
                state_dir, force=True, repo_path="hazure/qq-bridge")
        self.assertEqual(set(working), {"203.0.113.2", "198.51.100.1"})
        self.assertTrue(calls)
        self.assertTrue(all(timeout == deploy_mod.EDGE_PROBE_TIMEOUT
                            for _, timeout, _ in calls))
        self.assertTrue(all(repo == "hazure/qq-bridge"
                            for _, _, repo in calls))
        cache = json.loads(
            (state_dir / deploy_mod.EDGE_CACHE_NAME).read_text("utf-8"))
        self.assertEqual(set(cache["ips"]), set(working))

        # Fresh cache is reused without re-probing.
        with mock.patch.object(
                deploy_mod.urllib.request, "urlopen") as urlopen, \
             mock.patch.object(deploy_mod, "_probe_github_edge") as probe:
            cached = deploy_mod.discover_github_ips(
                state_dir, repo_path="hazure/qq-bridge")
            urlopen.assert_not_called()
            probe.assert_not_called()
        self.assertEqual(cached, cache["ips"])

        # If nothing passes the git probe, defaults are returned but never
        # cached as verified edges.
        with mock.patch.object(
                deploy_mod.urllib.request, "urlopen",
                return_value=io.BytesIO(json.dumps(meta).encode())), \
             mock.patch.object(deploy_mod, "_probe_github_edge",
                               return_value=False):
            fallback = deploy_mod.discover_github_ips(
                state_dir, force=True, repo_path="hazure/qq-bridge")
        self.assertEqual(fallback, list(deploy_mod.DEFAULT_GITHUB_IPS))
        cache = json.loads(
            (state_dir / deploy_mod.EDGE_CACHE_NAME).read_text("utf-8"))
        self.assertEqual(cache["ips"], [])

    def test_fetch_branch_promotes_working_edge_and_prunes_failed(self):
        state_dir = Path(self.tmp.name) / "fetch-state"
        state_dir.mkdir()
        dead_ip, good_ip, untried_ip = (
            "198.51.100.1", "203.0.113.2", "198.51.100.3")
        (state_dir / deploy_mod.EDGE_CACHE_NAME).write_text(json.dumps({
            "at": time.time(), "ips": [dead_ip, good_ip, untried_ip],
        }), encoding="utf-8")

        def fake_git(project, args, timeout=None, config=()):
            if args[:2] == ["remote", "get-url"]:
                return subprocess.CompletedProcess(
                    ["git"], 0,
                    "https://github.com/hazure/qq-bridge.git\n", "")
            if args[0] == "fetch":
                if config and config[0].endswith(f":{dead_ip}"):
                    raise subprocess.TimeoutExpired(["git"], timeout)
                self.assertEqual(
                    config[0],
                    f"http.curloptResolve=github.com:443:{good_ip}")
                return subprocess.CompletedProcess(["git"], 0, "", "")
            raise AssertionError(args)

        diagnostics = {}
        with mock.patch.object(deploy_mod, "git", side_effect=fake_git), \
             mock.patch.object(
                deploy_mod, "refresh_resolve_config",
                return_value={"state": "updated", "reason": "",
                              "local_state": "updated",
                              "global_state": "unchanged"}) as refresh:
            ok, error = deploy_mod.fetch_branch(
                self.project, "origin", "production", 8.0,
                state_dir=state_dir, diagnostics=diagnostics)
        self.assertTrue(ok)
        self.assertEqual(error, "")
        refresh.assert_called_once_with(self.project, good_ip)
        cache = json.loads(
            (state_dir / deploy_mod.EDGE_CACHE_NAME).read_text("utf-8"))
        self.assertEqual(cache["ips"], [good_ip, untried_ip])
        self.assertEqual(diagnostics["attempts"], 2)
        self.assertEqual(diagnostics["failed_attempts"], 1)
        self.assertEqual(diagnostics["resolve_refresh"], "updated")
        self.assertNotIn(dead_ip, json.dumps(diagnostics))
        self.assertNotIn(good_ip, json.dumps(diagnostics))

    def test_fetch_branch_refreshes_dead_local_resolve_and_falls_back(self):
        state_dir = Path(self.tmp.name) / "fetch-resolve-state"
        state_dir.mkdir()
        dead_ip, good_ip = "198.51.100.1", "203.0.113.2"
        cache_path = state_dir / deploy_mod.EDGE_CACHE_NAME
        cache_path.write_text(json.dumps({
            "at": time.time(), "ips": [dead_ip, good_ip],
        }), encoding="utf-8")
        git("config", "--local", "http.curloptResolve",
            f"github.com:443:{dead_ip}", cwd=self.project)
        global_cfg = self.home / ".gitconfig"
        global_cfg.write_text(
            f"[http]\n\tcurloptResolve = github.com:443:{dead_ip}\n",
            encoding="utf-8")

        def fake_git(project, args, timeout=None, config=()):
            if args[:2] == ["remote", "get-url"]:
                return subprocess.CompletedProcess(
                    ["git"], 0,
                    "https://github.com/hazure/qq-bridge.git\n", "")
            if args[0] == "fetch":
                if config and config[0].endswith(f":{dead_ip}"):
                    raise subprocess.TimeoutExpired(["git"], timeout)
                self.assertEqual(
                    config[0],
                    f"http.curloptResolve=github.com:443:{good_ip}")
                return subprocess.CompletedProcess(["git"], 0, "", "")
            raise AssertionError(args)

        diagnostics = {}
        with mock.patch.object(deploy_mod, "git", side_effect=fake_git), \
             mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=False), \
             mock.patch.object(
                deploy_mod, "discover_github_ips",
                return_value=[dead_ip, good_ip]) as discover:
            ok, error = deploy_mod.fetch_branch(
                self.project, "origin", "production", 8.0,
                state_dir=state_dir, diagnostics=diagnostics)
        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertTrue(all(call.kwargs.get("write_cache") is False
                            for call in discover.call_args_list))
        local_values = deploy_mod._read_resolve_values(
            deploy_mod._local_git_config_path(self.project))
        self.assertEqual(local_values, [f"github.com:443:{good_ip}"])
        self.assertIn(f"github.com:443:{good_ip}",
                      global_cfg.read_text(encoding="utf-8"))
        self.assertNotIn(dead_ip, global_cfg.read_text(encoding="utf-8"))
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(cache["ips"], [good_ip])
        self.assertEqual(diagnostics["resolve_refresh"], "updated")
        self.assertEqual(diagnostics["resolve_local"], "updated")
        self.assertEqual(diagnostics["resolve_global"], "updated")
        self.assertEqual(diagnostics["configured_candidates"], 1)
        self.assertNotIn(dead_ip, json.dumps(diagnostics))
        self.assertNotIn(good_ip, json.dumps(diagnostics))

    def test_refresh_resolve_config_skips_on_active_git_and_lock(self):
        local_cfg = deploy_mod._local_git_config_path(self.project)
        dead_ip, good_ip = "198.51.100.1", "203.0.113.2"
        git("config", "--local", "http.curloptResolve",
            f"github.com:443:{dead_ip}", cwd=self.project)
        global_cfg = self.home / ".gitconfig"
        global_cfg.write_text(
            f"[http]\n\tcurloptResolve = github.com:443:{dead_ip}\n",
            encoding="utf-8")
        local_before = local_cfg.read_text(encoding="utf-8")
        global_before = global_cfg.read_text(encoding="utf-8")
        with mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=True):
            skipped = deploy_mod.refresh_resolve_config(
                self.project, good_ip)
        self.assertEqual(skipped["state"], "skipped")
        self.assertEqual(skipped["reason"], "active_git_process")
        self.assertEqual(local_cfg.read_text(encoding="utf-8"), local_before)
        self.assertEqual(global_cfg.read_text(encoding="utf-8"),
                         global_before)
        lock = self.home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        with mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=False):
            partial = deploy_mod.refresh_resolve_config(
                self.project, good_ip)
        self.assertEqual(partial["state"], "partial")
        self.assertEqual(partial["reason"], "config_lock")
        self.assertEqual(partial["local_state"], "updated")
        self.assertEqual(partial["global_state"], "skipped_lock")
        self.assertEqual(deploy_mod._read_resolve_values(local_cfg),
                         [f"github.com:443:{good_ip}"])
        self.assertEqual(global_cfg.read_text(encoding="utf-8"),
                         global_before)
        serialized = json.dumps(partial, ensure_ascii=False)
        for secret in (dead_ip, good_ip, "github.com:443", str(local_cfg)):
            self.assertNotIn(secret, serialized)

    def test_fetch_branch_preserves_cache_when_all_edges_fail(self):
        state_dir = Path(self.tmp.name) / "fetch-fail-state"
        state_dir.mkdir()
        dead_ip = "198.51.100.1"
        cache_path = state_dir / deploy_mod.EDGE_CACHE_NAME
        cache_path.write_text(json.dumps({
            "at": time.time(), "ips": [dead_ip],
        }), encoding="utf-8")

        def fake_git(project, args, timeout=None, config=()):
            if args[:2] == ["remote", "get-url"]:
                return subprocess.CompletedProcess(
                    ["git"], 0,
                    "https://github.com/hazure/qq-bridge.git\n", "")
            raise subprocess.TimeoutExpired(["git"], timeout)

        diagnostics = {}
        with mock.patch.object(deploy_mod, "git", side_effect=fake_git), \
             mock.patch.object(
                deploy_mod, "discover_github_ips",
                return_value=[dead_ip]) as discover:
            ok, error = deploy_mod.fetch_branch(
                self.project, "origin", "production", 8.0,
                state_dir=state_dir, diagnostics=diagnostics)
        self.assertFalse(ok)
        self.assertEqual(error, "timeout")
        self.assertTrue(discover.called)
        self.assertTrue(all(
            call.kwargs.get("repo_path") == "hazure/qq-bridge"
            for call in discover.call_args_list))
        self.assertTrue(all(call.kwargs.get("write_cache") is False
                            for call in discover.call_args_list))
        cache = json.loads(cache_path.read_text("utf-8"))
        self.assertEqual(cache["ips"], [dead_ip])
        self.assertTrue(diagnostics["cache_preserved"])
        self.assertEqual(diagnostics["error_kind"], "timeout")
        self.assertNotIn(dead_ip, json.dumps(diagnostics))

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

    def test_bootstrap_ops_creates_verified_runtime_idempotently(self):
        self.write_ops(self.project, "1")
        app_before = (self.project / "app.py").read_text(encoding="utf-8")
        args = [
            "--project-dir", str(self.project),
            "--state-dir", str(self.state_dir),
            "--ops-install-dir", str(self.ops_dir),
            "--bootstrap-ops",
        ]
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), \
             mock.patch.object(deploy_mod.subprocess, "run",
                               side_effect=AssertionError("must not run commands")):
            rc = deploy_mod.main(args)
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "updated")
        self.assertEqual(payload["files"], 4)
        self.assertEqual(payload["changed"], 4)
        self.assertTrue(payload["drift_detected"])
        self.assertTrue(payload["verified"])
        self.assertTrue(payload["mode_ok"])
        self.assertEqual(payload["regular"], 4)
        self.assertEqual(payload["executable"], 4)
        self.assertEqual(payload["content_match"], 4)
        self.assertEqual(payload["source_digest"], payload["installed_digest"])
        self.assertEqual(payload["error"], "")
        for name, text in self._ops_text("1").items():
            path = self.ops_dir / name
            self.assertFalse(path.is_symlink())
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            self.assertEqual(path.read_text(encoding="utf-8"), text)
        self.assertEqual(list(self.ops_dir.glob(".*")), [])
        state_text = (self.state_dir / "deploy_state.json").read_text(
            encoding="utf-8")
        state = json.loads(state_text)
        self.assertTrue(state["ops_sync"]["verified"])
        self.assertTrue(state["ops_sync"]["mode_ok"])
        self.assertTrue(state["ops_bootstrap"]["verified"])
        self.assertTrue(state["ops_bootstrap"]["mode_ok"])
        self.assertEqual(state["ops_bootstrap"]["files"], 4)
        self.assertNotIn("# deploy v1", state_text)
        self.assertNotIn(str(self.ops_dir), state_text)
        # Business files and service lifecycle are untouched by bootstrap.
        self.assertEqual((self.project / "app.py").read_text(
            encoding="utf-8"), app_before)
        # Repeated execution is an idempotent no-op.
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            rc = deploy_mod.main(args)
        self.assertEqual(rc, 0)
        second = json.loads(out.getvalue())
        self.assertEqual(second["state"], "synced")
        self.assertEqual(second["changed"], 0)
        self.assertFalse(second["drift_detected"])
        self.assertTrue(second["verified"])
        self.assertTrue(second["mode_ok"])
        self.assertEqual(second["source_digest"], second["installed_digest"])
        self.assertNotIn(str(self.ops_dir), out.getvalue())
        self.assertNotIn("# deploy v1", out.getvalue())

    def test_ops_verify_detects_and_repairs_mode_and_symlink_drift(self):
        self.write_ops(self.project, "1")
        first = deploy_mod.bootstrap_ops_only(
            self.project, self.state_dir, self.ops_dir)
        self.assertTrue(first["verified"])
        os.chmod(self.ops_dir / "deploy.py", 0o644)
        mode_check = deploy_mod.verify_ops_install(
            self.project, self.ops_dir)
        self.assertFalse(mode_check["verified"])
        self.assertEqual(mode_check["regular"], 4)
        self.assertEqual(mode_check["executable"], 3)
        self.assertEqual(mode_check["content_match"], 4)
        self.assertEqual(mode_check["error"], "mode_mismatch")
        repaired = deploy_mod.sync_ops_runtime(self.project, self.ops_dir)
        self.assertEqual(repaired["state"], "updated")
        self.assertEqual(repaired["changed"], 1)
        self.assertTrue(repaired["verified"])
        self.assertTrue(repaired["mode_ok"])
        self.assertEqual((self.ops_dir / "deploy.py").stat().st_mode & 0o777,
                         0o755)
        target = self.ops_dir / "self_heal.py"
        outside = Path(self.tmp.name) / "linked-copy.py"
        outside.write_text(self._ops_text("1")["self_heal.py"],
                           encoding="utf-8")
        target.unlink()
        target.symlink_to(outside)
        link_check = deploy_mod.verify_ops_install(
            self.project, self.ops_dir)
        self.assertFalse(link_check["verified"])
        self.assertEqual(link_check["regular"], 3)
        self.assertEqual(link_check["content_match"], 3)
        self.assertEqual(link_check["error"], "non_regular_file")
        self.assertNotIn(str(self.ops_dir), json.dumps(link_check))
        repaired_link = deploy_mod.sync_ops_runtime(
            self.project, self.ops_dir)
        self.assertEqual(repaired_link["state"], "updated")
        self.assertEqual(repaired_link["changed"], 1)
        self.assertTrue(repaired_link["verified"])
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        self.assertTrue(outside.exists())
        final_check = deploy_mod.verify_ops_install(
            self.project, self.ops_dir)
        self.assertTrue(final_check["verified"])
        self.assertEqual(final_check["regular"], 4)
        self.assertEqual(final_check["executable"], 4)
        self.assertEqual(final_check["content_match"], 4)
        self.assertEqual(final_check["source_digest"],
                         final_check["installed_digest"])
        self.assertEqual(final_check["error"], "")

    def test_git_config_health_reports_stale_lock_without_modifying(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        global_cfg = home / ".gitconfig"
        original = (
            "[http]\n"
            "\tcurloptResolve = github.com:443:203.0.113.9\n"
            "\tcurloptResolve = example.org:443:198.51.100.7\n")
        global_cfg.write_text(original, encoding="utf-8")
        lock = home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        now = time.time()
        os.utime(lock, (now - 3600, now - 3600))
        git("config", "--local", "http.curloptResolve",
            "github.com:443:203.0.113.9", cwd=self.project)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / deploy_mod.EDGE_CACHE_NAME).write_text(json.dumps({
            "at": now - 120, "ips": ["203.0.113.9", "203.0.113.10"],
        }), encoding="utf-8")
        env = {"HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config")}
        with mock.patch.dict(os.environ, env, clear=False):
            report = deploy_mod.git_config_health(
                self.project, self.state_dir, now=now, active_git=False)
        self.assertTrue(report["read_only"])
        self.assertTrue(report["global_lock"])
        self.assertFalse(report["local_lock"])
        self.assertGreaterEqual(report["lock_age_s"], 3599)
        self.assertEqual(report["global_entries"], 2)
        self.assertTrue(report["global_has_github"])
        self.assertEqual(report["local_entries"], 1)
        self.assertTrue(report["local_has_github"])
        self.assertTrue(report["matches_edge_cache"])
        self.assertEqual(report["edge_cache_entries"], 2)
        self.assertGreaterEqual(report["edge_cache_age_s"], 119)
        self.assertIn("stale_global_gitconfig_lock", report["warnings"])
        self.assertIn("resolve_update_blocked_by_lock", report["warnings"])
        self.assertEqual(report["recommended_action"],
                         "verify_no_git_process_then_remove_lock")
        serialized = json.dumps(report, ensure_ascii=False)
        for secret in ("203.0.113.9", "203.0.113.10", "198.51.100.7",
                       "example.org", "github.com:443"):
            self.assertNotIn(secret, serialized)
        # Diagnostic is strictly read-only: locks/config files unchanged.
        self.assertTrue(lock.exists())
        self.assertEqual(global_cfg.read_text(encoding="utf-8"), original)

    def test_git_config_health_active_lock_and_mismatch_warnings(self):
        home = Path(self.tmp.name) / "home2"
        home.mkdir()
        cfg = home / ".gitconfig"
        cfg.write_text(
            "[http]\n\tcurloptResolve = example.org:443:203.0.113.4\n",
            encoding="utf-8")
        git("config", "--local", "http.curloptResolve",
            "github.com:443:203.0.113.4", cwd=self.project)
        local_lock = self.project / ".git" / "config.lock"
        local_lock.write_text("", encoding="utf-8")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / deploy_mod.EDGE_CACHE_NAME).write_text(json.dumps({
            "at": time.time(), "ips": ["203.0.113.99"],
        }), encoding="utf-8")
        env = {"HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config")}
        with mock.patch.dict(os.environ, env, clear=False):
            report = deploy_mod.git_config_health(
                self.project, self.state_dir, active_git=True)
        self.assertFalse(report["global_lock"])
        self.assertTrue(report["local_lock"])
        self.assertIn("active_local_gitconfig_lock", report["warnings"])
        self.assertNotIn("stale_local_gitconfig_lock", report["warnings"])
        self.assertNotIn("resolve_update_blocked_by_lock",
                         report["warnings"])
        self.assertIn("global_resolve_unexpected_host", report["warnings"])
        self.assertIn("resolve_ip_not_in_edge_cache", report["warnings"])
        self.assertEqual(report["recommended_action"], "")
        serialized = json.dumps(report, ensure_ascii=False)
        for secret in ("203.0.113.4", "203.0.113.99", "example.org"):
            self.assertNotIn(secret, serialized)
        # Clean state yields no warnings.
        local_lock.unlink()
        cfg.unlink()
        git("config", "--local", "--unset-all", "http.curloptResolve",
            cwd=self.project, check=False)
        with mock.patch.dict(os.environ, env, clear=False):
            clean = deploy_mod.git_config_health(
                self.project, self.state_dir, active_git=False)
        self.assertEqual(clean["warnings"], [])
        self.assertIsNone(clean["matches_edge_cache"])

    def test_active_git_process_detects_helpers_and_skips_own_pid(self):
        proc_root = Path(self.tmp.name) / "proc"
        self.assertFalse(deploy_mod._active_git_process(proc_root=proc_root))
        proc_root.mkdir()

        def make_proc(pid, comm="", cmdline=()):
            entry = proc_root / str(pid)
            entry.mkdir()
            (entry / "comm").write_text(comm + "\n", encoding="utf-8")
            raw = b"".join(part.encode("utf-8") + b"\x00"
                           for part in cmdline)
            (entry / "cmdline").write_bytes(raw)
            return entry

        def drop(entry):
            for child in entry.iterdir():
                child.unlink()
            entry.rmdir()

        helper = make_proc(
            101, comm="git-remote-http",
            cmdline=("/usr/lib/git-core/git-remote-http", "origin", "x"))
        self.assertTrue(deploy_mod._active_git_process(proc_root=proc_root))
        drop(helper)
        helper_alt = make_proc(
            102, comm="python3",
            cmdline=("/usr/lib/git-core/git-remote-https", "origin", "x"))
        self.assertTrue(deploy_mod._active_git_process(proc_root=proc_root))
        drop(helper_alt)
        # Non-git processes, including a prefix lookalike, do not match.
        other = make_proc(103, comm="digit", cmdline=("digit", "serve"))
        self.assertFalse(deploy_mod._active_git_process(proc_root=proc_root))
        drop(other)
        main_git = make_proc(104, comm="git", cmdline=("git", "fetch"))
        self.assertTrue(deploy_mod._active_git_process(proc_root=proc_root))
        marker = proc_root / "not-a-pid"
        marker.mkdir()
        with mock.patch.object(deploy_mod.os, "getpid", return_value=104):
            self.assertFalse(
                deploy_mod._active_git_process(proc_root=proc_root))
        drop(main_git)
        marker.rmdir()
        self.assertFalse(deploy_mod._active_git_process(proc_root=proc_root))

    def test_git_timeout_kills_process_group_children(self):
        fake_bin = Path(self.tmp.name) / "fake-bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        pid_file = Path(self.tmp.name) / "child.pid"
        fake_git.write_text(
            "#!/bin/sh\n"
            "sleep 30 &\n"
            "echo \"$!\" > \"$QQ_TEST_PID_FILE\"\n"
            "wait\n",
            encoding="utf-8")
        fake_git.chmod(0o755)
        env = {
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "QQ_TEST_PID_FILE": str(pid_file),
        }
        started = time.monotonic()
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                deploy_mod.git(self.project, ["fetch"], timeout=1.0)
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.cmd[0], "git")
        self.assertEqual(caught.exception.timeout, 1.0)
        self.assertLess(elapsed, 5.0)
        self.assertTrue(pid_file.exists(), "fake git did not spawn child")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("child process survived git timeout")
        finally:
            try:
                os.kill(child_pid, 9)
            except ProcessLookupError:
                pass

    def test_git_config_health_stale_lock_warning_stable_during_activity(self):
        home = Path(self.tmp.name) / "home-stable"
        home.mkdir()
        cfg = home / ".gitconfig"
        cfg.write_text(
            "[http]\n\tcurloptResolve = github.com:443:203.0.113.9\n",
            encoding="utf-8")
        lock = home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        now = time.time()
        old = now - 3600
        os.utime(lock, (old, old))
        git("config", "--local", "http.curloptResolve",
            "github.com:443:203.0.113.9", cwd=self.project)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / deploy_mod.EDGE_CACHE_NAME).write_text(json.dumps({
            "at": now - 60, "ips": ["203.0.113.9"],
        }), encoding="utf-8")
        env = {"HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config")}
        with mock.patch.dict(os.environ, env, clear=False):
            with_active = deploy_mod.git_config_health(
                self.project, self.state_dir, now=now, active_git=True)
            without_active = deploy_mod.git_config_health(
                self.project, self.state_dir, now=now, active_git=False)
        self.assertEqual(with_active["warnings"],
                         without_active["warnings"])
        for report in (with_active, without_active):
            self.assertIn("stale_global_gitconfig_lock",
                          report["warnings"])
            self.assertIn("resolve_update_blocked_by_lock",
                          report["warnings"])
            self.assertNotIn("active_global_gitconfig_lock",
                             report["warnings"])
        self.assertTrue(with_active["git_process_active"])
        self.assertEqual(with_active["recommended_action"], "")
        self.assertEqual(without_active["recommended_action"],
                         "verify_no_git_process_then_remove_lock")
        # A young lock with an active git process is still active_*.
        os.utime(lock, (now, now))
        with mock.patch.dict(os.environ, env, clear=False):
            young = deploy_mod.git_config_health(
                self.project, self.state_dir, now=now, active_git=True)
        self.assertIn("active_global_gitconfig_lock", young["warnings"])
        self.assertNotIn("stale_global_gitconfig_lock", young["warnings"])
        self.assertNotIn("resolve_update_blocked_by_lock",
                         young["warnings"])
        self.assertEqual(young["recommended_action"], "")

    def test_deploy_records_git_config_diagnostic_and_cli(self):
        home = Path(self.tmp.name) / "home3"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[http]\n\tcurloptResolve = github.com:443:203.0.113.9\n",
            encoding="utf-8")
        (home / ".gitconfig.lock").write_text("", encoding="utf-8")
        env = {"HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config")}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=False):
            state = self.deploy(FakeOps([True]))
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                rc = deploy_mod.main([
                    "--project-dir", str(self.project),
                    "--state-dir", str(self.state_dir),
                    "--diagnose-git-config"])
        self.assertEqual(state["last_result"], "baseline_synced")
        diag = state["git_config"]
        self.assertTrue(diag["global_lock"])
        self.assertIn("stale_global_gitconfig_lock", diag["warnings"])
        state_text = (self.state_dir / "deploy_state.json").read_text(
            encoding="utf-8")
        history_text = (self.state_dir / "deploy_history.jsonl").read_text(
            encoding="utf-8")
        for text in (state_text, history_text):
            self.assertNotIn("203.0.113.9", text)
        self.assertNotIn("curl", state_text)
        history = json.loads(history_text.strip().splitlines()[-1])
        self.assertIn("stale_global_gitconfig_lock",
                      history["git_config_warnings"])
        self.assertEqual(rc, 0)
        cli_report = json.loads(out.getvalue())
        self.assertTrue(cli_report["read_only"])
        self.assertIn("stale_global_gitconfig_lock",
                      cli_report["warnings"])
        self.assertNotIn("203.0.113.9", out.getvalue())

    def test_cleanup_stale_git_locks_requires_confirm_and_safety_gates(self):
        home = Path(self.tmp.name) / "home-cleanup"
        home.mkdir()
        global_cfg = home / ".gitconfig"
        original = (
            "[http]\n"
            "\tcurloptResolve = github.com:443:203.0.113.9\n")
        global_cfg.write_text(original, encoding="utf-8")
        lock = home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        now = time.time()
        os.utime(lock, (now - 3600, now - 3600))
        git("config", "--local", "http.curloptResolve",
            "github.com:443:203.0.113.9", cwd=self.project)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / deploy_mod.EDGE_CACHE_NAME).write_text(json.dumps({
            "at": now - 60, "ips": ["203.0.113.9"],
        }), encoding="utf-8")
        env = {"HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config")}
        with mock.patch.dict(os.environ, env, clear=False):
            refused = deploy_mod.cleanup_stale_git_locks(
                self.project, self.state_dir, now=now,
                active_git=False, confirm=False)
            self.assertEqual(refused["state"], "refused")
            self.assertEqual(refused["reason"], "confirmation_required")
            self.assertTrue(lock.exists())
            active = deploy_mod.cleanup_stale_git_locks(
                self.project, self.state_dir, now=now,
                active_git=True, confirm=True)
            self.assertEqual(active["reason"], "active_git_process")
            self.assertTrue(lock.exists())
            young = deploy_mod.cleanup_stale_git_locks(
                self.project, self.state_dir, now=now,
                active_git=False, min_age_s=7200, confirm=True)
            self.assertEqual(young["reason"], "lock_too_young")
            self.assertTrue(lock.exists())
            cleaned = deploy_mod.cleanup_stale_git_locks(
                self.project, self.state_dir, now=now,
                active_git=False, confirm=True)
        self.assertEqual(cleaned["state"], "cleaned")
        self.assertEqual(cleaned["removed"], 1)
        self.assertEqual(cleaned["reason"], "")
        self.assertFalse(lock.exists())
        self.assertEqual(global_cfg.read_text(encoding="utf-8"), original)
        self.assertNotIn("stale_global_gitconfig_lock",
                         cleaned["warnings_after"])
        self.assertNotIn("resolve_update_blocked_by_lock",
                         cleaned["warnings_after"])
        self.assertTrue(cleaned["matches_edge_cache"])
        for secret in ("203.0.113.9", "github.com:443"):
            self.assertNotIn(secret, json.dumps(cleaned, ensure_ascii=False))
        # A second cleanup is a safe no-op.
        with mock.patch.dict(os.environ, env, clear=False):
            noop = deploy_mod.cleanup_stale_git_locks(
                self.project, self.state_dir, now=now,
                active_git=False, confirm=True)
        self.assertEqual(noop["state"], "noop")
        self.assertEqual(noop["reason"], "no_stale_lock")

    def test_cleanup_stale_git_locks_cli_requires_confirm(self):
        home = Path(self.tmp.name) / "home-cleanup-cli"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[http]\n\tcurloptResolve = github.com:443:203.0.113.9\n",
            encoding="utf-8")
        lock = home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        env = {"HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config")}
        base_args = [
            "--project-dir", str(self.project),
            "--state-dir", str(self.state_dir),
            "--cleanup-stale-git-locks",
        ]
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=False):
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                rc = deploy_mod.main(base_args)
            self.assertEqual(rc, 1)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["reason"], "confirmation_required")
            self.assertTrue(lock.exists())
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                rc = deploy_mod.main(base_args + ["--confirm-cleanup"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["state"], "cleaned")
            self.assertEqual(payload["removed"], 1)
            self.assertFalse(lock.exists())
            self.assertNotIn("203.0.113.9", out.getvalue())

    def test_abandoned_git_lock_auto_cleaned_after_24h_without_git(self):
        cfg = self.home / ".gitconfig"
        original = (
            "[http]\n"
            "\tcurloptResolve = github.com:443:203.0.113.9\n")
        cfg.write_text(original, encoding="utf-8")
        lock = self.home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        old = time.time() - 90000
        os.utime(lock, (old, old))
        with mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=False):
            state = self.deploy(FakeOps([True]))
            second = self.deploy(FakeOps([True]))
        self.assertEqual(state["last_result"], "baseline_synced")
        self.assertFalse(lock.exists())
        cleanup = state["git_config_cleanup"]
        self.assertEqual(cleanup["state"], "cleaned")
        self.assertEqual(cleanup["reason"], "")
        self.assertEqual(cleanup["removed"], 1)
        self.assertEqual(cleanup["min_age_s"], 86400)
        warnings = state["git_config"]["warnings"]
        self.assertNotIn("stale_global_gitconfig_lock", warnings)
        self.assertNotIn("resolve_update_blocked_by_lock", warnings)
        self.assertEqual(cfg.read_text(encoding="utf-8"), original)
        state_text = (self.state_dir / "deploy_state.json").read_text(
            encoding="utf-8")
        history = [
            json.loads(line) for line in
            (self.state_dir / "deploy_history.jsonl").read_text(
                encoding="utf-8").splitlines()
        ]
        self.assertIn("git_config_cleanup", history[-2])
        for text in (json.dumps(state, ensure_ascii=False), state_text):
            self.assertNotIn("203.0.113.9", text)
            self.assertNotIn(str(lock), text)
        self.assertEqual(second["git_config_cleanup"]["state"], "noop")
        self.assertEqual(second["git_config_cleanup"]["reason"],
                         "no_stale_lock")

    def test_auto_cleanup_keeps_young_stale_lock(self):
        cfg = self.home / ".gitconfig"
        cfg.write_text(
            "[http]\n\tcurloptResolve = github.com:443:203.0.113.9\n",
            encoding="utf-8")
        lock = self.home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        age = time.time() - 3600
        os.utime(lock, (age, age))
        with mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=False):
            state = self.deploy(FakeOps([True]))
        self.assertTrue(lock.exists())
        cleanup = state["git_config_cleanup"]
        self.assertEqual(cleanup["state"], "refused")
        self.assertEqual(cleanup["reason"], "lock_too_young")
        self.assertEqual(cleanup["removed"], 0)
        self.assertIn("stale_global_gitconfig_lock",
                      state["git_config"]["warnings"])
        self.assertIn("resolve_update_blocked_by_lock",
                      state["git_config"]["warnings"])

    def test_auto_cleanup_refuses_when_git_process_active(self):
        cfg = self.home / ".gitconfig"
        cfg.write_text(
            "[http]\n\tcurloptResolve = github.com:443:203.0.113.9\n",
            encoding="utf-8")
        lock = self.home / ".gitconfig.lock"
        lock.write_text("", encoding="utf-8")
        old = time.time() - 90000
        os.utime(lock, (old, old))
        with mock.patch.object(deploy_mod, "_active_git_process",
                               return_value=True):
            state = self.deploy(FakeOps([True]))
        self.assertTrue(lock.exists())
        cleanup = state["git_config_cleanup"]
        self.assertEqual(cleanup["state"], "refused")
        self.assertEqual(cleanup["reason"], "active_git_process")
        self.assertEqual(cleanup["removed"], 0)
        self.assertIn("stale_global_gitconfig_lock",
                      state["git_config"]["warnings"])

    def test_brief_exposes_git_config_summary(self):
        ops = Path(self.tmp.name) / "brief-ops"
        ops.mkdir()
        (ops / "latest.json").write_text("{}", encoding="utf-8")
        (ops / "deploy_state.json").write_text(json.dumps({
            "last_result": "idle",
            "git_config": {
                "global_lock": True,
                "local_lock": False,
                "lock_age_s": 3600,
                "git_process_active": False,
                "global_entries": 1,
                "local_entries": 0,
                "global_has_github": True,
                "local_has_github": False,
                "matches_edge_cache": None,
                "edge_cache_entries": 0,
                "edge_cache_age_s": None,
                "recommended_action":
                    "verify_no_git_process_then_remove_lock",
                "warnings": ["stale_global_gitconfig_lock"],
            },
        }), encoding="utf-8")
        problem = Path(self.tmp.name) / "Problem.md"
        problem.write_text("# empty\n", encoding="utf-8")
        with mock.patch.object(autonomy_check, "OPS", ops), \
             mock.patch.object(autonomy_check, "PROBLEM_FILE", problem), \
             mock.patch.object(autonomy_check, "ROADMAP", ops / "ROADMAP.md"), \
             mock.patch.object(autonomy_check, "BACKLOG", ops / "BACKLOG.md"):
            brief = autonomy_check.build_brief(
                "feature", 0.0, time.time(), {})
        self.assertIn('"global_lock": true', brief)
        self.assertIn("stale_global_gitconfig_lock", brief)
        self.assertIn("verify_no_git_process_then_remove_lock", brief)
        self.assertNotIn("203.0.113.9", brief)


if __name__ == "__main__":
    unittest.main(verbosity=1)
