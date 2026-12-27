import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from scripts import sdk_log_audit as audit


class SDKLogAuditTests(unittest.TestCase):
    SENTINEL = "SENTINEL-SDK-PAYLOAD-DO-NOT-LEAK"

    def _write(self, root, name, text):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_installed_sdk_has_no_unknown_high(self):
        sdk_path = audit.locate_sdk()
        if sdk_path is None:
            self.skipTest("qqbot_agent_sdk is not installed")
        result = audit.audit_sdk(sdk_path)
        self.assertTrue(result["available"])
        self.assertGreaterEqual(result["module_count"], 10)
        self.assertGreaterEqual(result["call_count"], 100)
        self.assertEqual(result["unknown_high"], 0)
        self.assertEqual(result["findings"], [])
        self.assertGreaterEqual(result["covered_high"], 30)
        self.assertIn("repr_format", result["covered_categories"])
        self.assertIn("sensitive_field", result["covered_categories"])
        self.assertIn("sensitive_argument", result["covered_categories"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = audit.main(["--sdk-path", str(sdk_path), "--strict"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("unknown_high=0", out)
        self.assertNotIn("FINDING ", out)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = audit.main(["--sdk-path", str(sdk_path), "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["unknown_high"], 0)
        self.assertEqual(payload["findings"], [])

    def test_injected_sensitive_templates_flagged_without_leaking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                "evil.py",
                f'''import logging
logger = logging.getLogger(__name__)
def emit():
    raw = "{self.SENTINEL}"
    logger.warning("got %r", raw)
    logger.info("payload=%s", raw)
    logger.error(f"raw {{raw}}")
    logger.debug("extra %s", raw)
    logger.info("safe count=%d", 3)
''')
            self._write(root, "broken.py", "def broken(:\n    pass\n")

            result = audit.audit_sdk(root)
            categories = {row["category"] for row in result["findings"]}
            self.assertTrue({
                "repr_format",
                "sensitive_field",
                "dynamic_format",
                "sensitive_argument",
                "parse_error",
            }.issubset(categories))
            self.assertEqual(
                result["unknown_high"], len(result["findings"]))
            self.assertGreaterEqual(result["unknown_high"], 5)
            for row in result["findings"]:
                self.assertEqual(
                    set(row), {"module", "line", "category"})
                self.assertIn(row["category"], audit.HIGH_CATEGORIES)
                self.assertRegex(row["module"], r"^[A-Za-z0-9_./-]+$")
                self.assertIsInstance(row["line"], int)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = audit.main(
                    ["--sdk-path", str(root), "--strict"])
            self.assertEqual(rc, 2)
            out = buf.getvalue()
            self.assertIn("FINDING module=evil.py", out)
            self.assertIn("category=repr_format", out)
            for leaked in (
                    self.SENTINEL, "payload=%s", "logger.info",
                    "raw =", str(root)):
                self.assertNotIn(leaked, out)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = audit.main(["--sdk-path", str(root), "--json"])
            self.assertEqual(rc, 0)
            raw_json = buf.getvalue()
            self.assertNotIn(self.SENTINEL, raw_json)
            self.assertNotIn(str(root), raw_json)
            payload = json.loads(raw_json)
            self.assertEqual(
                payload["unknown_high"], result["unknown_high"])

    def test_known_covered_template_stays_quiet_when_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                "media_loader.py",
                '''import logging
logger = logging.getLogger(__name__)
def emit(tag, upload_id, block_size, parts, concurrency):
    logger.info(
        "[%s] Prepared: upload_id=%s block_size=%s parts=%d concurrency=%d",
        tag, upload_id, block_size, parts, concurrency)
''')
            result = audit.audit_sdk(root)
            self.assertEqual(result["unknown_high"], 0)
            self.assertEqual(result["findings"], [])
            self.assertEqual(result["covered_high"], 1)
            self.assertEqual(
                result["covered_categories"], {"sensitive_field": 1})

    def test_missing_sdk_path_reports_fixed_error_without_path(self):
        missing = str(Path(tempfile.gettempdir()) / (
            "sentinel-missing-sdk-path-" + self.SENTINEL))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = audit.main(["--sdk-path", missing, "--json"])
        self.assertEqual(rc, 1)
        output = buf.getvalue()
        self.assertNotIn(missing, output)
        self.assertNotIn(self.SENTINEL, output)
        self.assertEqual(
            json.loads(output),
            {"available": False, "error": "sdk_not_found"})


if __name__ == "__main__":
    unittest.main()
