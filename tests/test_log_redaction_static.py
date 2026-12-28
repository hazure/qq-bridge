#!/usr/bin/env python3
"""Static gate against sensitive values in production logger calls.

The bridge handles QQ openids, group ids, nicknames, message bodies,
memory text, captions, titles and queries.  Logs are diagnostic only:
they may carry counts, booleans, coarse kinds and irreversible short
fingerprints, never raw identifiers or content.  This gate parses the
production modules (root modules plus all plugin subpackages, including
their ``__init__.py`` implementations) with ``ast`` and rejects logger
interpolation that contains a sensitive expression or a lossy raw slice.

Whitelisted structural forms (kept deliberately small):
  * names ending in ``_len`` / ``_present`` / ``_count`` / ``_fp`` /
    ``_digest`` / ``_kind`` / ``_type`` / ``_score`` / ``_hash``
  * exact helper calls: len, bool, type, int, float, round,
    _id_digest, _scope_kind
  * exception type names via ``type(exc).__name__``
  * fixed enum field access like ``record["scene"]`` /
    ``hit.get("source")``

A future exception must be added to the whitelist explicitly with a
comment explaining why the value is safe; do not echo raw content.
"""
import ast
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daemon  # noqa: E402
import features  # noqa: E402
import plugins  # noqa: E402

LOG_METHODS = {
    "debug", "info", "warning", "warn", "error", "exception", "critical",
}
LOGGER_NAMES = {"logger", "logging"}

# Identifier tokens that mark a value as sensitive when passed to a log.
SENSITIVE_TOKENS = {
    "sender", "senders", "openid", "openids", "group", "groups",
    "chat", "target", "targets", "nickname", "nicknames",
    "label", "labels", "content", "contents", "text", "texts",
    "query", "queries", "tag", "tags", "title", "titles",
    "detail", "details", "description", "descriptions",
    "caption", "captions", "mood", "moods", "fact", "facts",
    "scope", "scopes", "speaker", "speakers", "key", "keys",
    "user", "raw", "body", "exc", "exception",
    "msg", "message", "messages", "reply", "replies",
    # Filesystem paths/filenames are opaque identifiers too: inbox, outbox
    # and proactive queue files are named after raw message ids, so even a
    # bare basename/stem/destination path must never be logged verbatim.
    "path", "paths", "file", "files", "filename", "filenames",
    "stem", "stems", "dest", "dests", "dir", "dirs",
    "directory", "directories",
}

# Explicit structural whitelist: only these suffixes are trusted as
# non-sensitive summaries.  A bare suffix match is checked on the whole
# identifier before sensitive-token matching.
SAFE_SUFFIXES = (
    "_len", "_present", "_count", "_fp", "_digest", "_kind",
    "_type", "_score", "_hash",
)

# Exact call whitelist: these helpers only return length/flag/type or an
# irreversible/coarse summary.  Do not add arbitrary helpers here.
SAFE_HELPERS = {
    "len", "bool", "type", "int", "float", "round",
    "_id_digest", "_scope_kind",
    "safe_exception_summary", "_safe_media_archive_error",
}

# Helpers that turn an exception into (fixed type, scrubbed summary).
# Anything else that reads an exception must not reach a logger.
SAFE_EXCEPTION_HELPERS = {
    "safe_exception_summary", "_safe_media_archive_error",
}

PRINTF_RE = re.compile(
    r"%(?:\([^)]*\))?[#0\- +']*(?:\*|\d+)?"
    r"(?:\.(?:\*|\d+))?[hlL]?([diouxXeEfFgGcrsa%])"
)


def _tokens(name):
    return [t for t in re.split(r"[^a-z0-9]+", str(name).lower()) if t]


def _is_safe_name(name):
    lname = str(name or "").lower()
    if any(lname.endswith(suffix) for suffix in SAFE_SUFFIXES):
        return True
    return not any(tok in SENSITIVE_TOKENS for tok in _tokens(lname))


def _is_safe_field_key(value):
    """Constant subscript/``get`` key: enum-ish names are allowed."""
    if not isinstance(value, str):
        return True
    return _is_safe_name(value)


def _call_name(func):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _is_safe_expr(node):
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return _is_safe_name(node.id)
    if isinstance(node, ast.Attribute):
        if node.attr in ("__name__", "__qualname__"):
            return True
        if any(node.attr.lower().endswith(s) for s in SAFE_SUFFIXES):
            return True
        if not _is_safe_name(node.attr):
            return False
        return _is_safe_expr(node.value)
    if isinstance(node, ast.Subscript):
        if not _is_safe_expr(node.value):
            return False
        sl = node.slice
        if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
            return _is_safe_field_key(sl.value)
        if isinstance(sl, ast.Slice):
            return all(
                part is None or _is_safe_expr(part)
                for part in (sl.lower, sl.upper, sl.step))
        return _is_safe_expr(sl)
    if isinstance(node, ast.Call):
        func = node.func
        name = _call_name(func)
        if isinstance(func, ast.Name) and name in SAFE_HELPERS:
            return True
        # dict.get("fixed_enum_field") and .get(default) are structural.
        if isinstance(func, ast.Attribute) and func.attr == "get":
            if node.keywords or not _is_safe_expr(func.value):
                return False
            if not node.args:
                return False
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(
                    first.value, str):
                if not _is_safe_field_key(first.value):
                    return False
            elif not _is_safe_expr(first):
                return False
            return all(_is_safe_expr(arg) for arg in node.args[1:])
        # ``"{}".format(...)`` is checked separately by the log-call rule.
        if isinstance(func, ast.Attribute) and func.attr == "format":
            return (
                _is_safe_expr(func.value)
                and all(_is_safe_expr(a) for a in node.args)
                and all(_is_safe_expr(k.value) for k in node.keywords)
            )
        # Unknown calls: allow only when receiver/args are all safe.
        recv_ok = True
        if isinstance(func, ast.Attribute):
            recv_ok = _is_safe_expr(func.value)
        return (
            recv_ok
            and all(_is_safe_expr(a) for a in node.args)
            and all(_is_safe_expr(k.value) for k in node.keywords)
        )
    if isinstance(node, ast.JoinedStr):
        return all(_is_safe_expr(v) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        if node.conversion not in (-1, None):
            return False
        if node.format_spec is not None and not _is_safe_expr(
                node.format_spec):
            return False
        return _is_safe_expr(node.value)
    if isinstance(node, ast.Slice):
        return all(
            part is None or _is_safe_expr(part)
            for part in (node.lower, node.upper, node.step))
    if isinstance(node, ast.BinOp):
        return _is_safe_expr(node.left) and _is_safe_expr(node.right)
    if isinstance(node, ast.UnaryOp):
        return _is_safe_expr(node.operand)
    if isinstance(node, ast.BoolOp):
        return all(_is_safe_expr(v) for v in node.values)
    if isinstance(node, ast.Compare):
        return (
            _is_safe_expr(node.left)
            and all(_is_safe_expr(c) for c in node.comparators)
        )
    if isinstance(node, ast.IfExp):
        return (
            _is_safe_expr(node.test)
            and _is_safe_expr(node.body)
            and _is_safe_expr(node.orelse)
        )
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_safe_expr(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _is_safe_expr(k)) and _is_safe_expr(v)
            for k, v in zip(node.keys, node.values)
        )
    # Unknown expression node: fail closed when it recursively contains
    # a sensitive identifier or field key.
    return all(
        _is_safe_expr(child)
        for child in ast.iter_child_nodes(node)
        if isinstance(child, ast.expr)
    )


def _format_has_raw_repr(fmt):
    for match in PRINTF_RE.finditer(fmt):
        if match.group(1) in ("r", "a"):
            return True
    return False


def _references_raw_exception(node, exc_names):
    """True when *node* exposes an exception object/message verbatim.

    ``type(exc).__name__`` and calls to the scrubbed exception-summary
    helpers are the only allowed ways to mention an exception in logs.
    """
    if not exc_names:
        return False
    if isinstance(node, ast.Call):
        if _call_name(node.func) in SAFE_EXCEPTION_HELPERS:
            return False
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "__name__"
        and isinstance(node.value, ast.Call)
        and _call_name(node.value.func) == "type"
        and len(node.value.args) == 1
        and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id in exc_names
    ):
        return False
    if isinstance(node, ast.Name) and node.id in exc_names:
        return True
    return any(
        _references_raw_exception(child, exc_names)
        for child in ast.iter_child_nodes(node)
    )


def _check_log_call(call, filename, violations, exc_names=frozenset()):
    if isinstance(call.func, ast.Attribute) and call.func.attr == "exception":
        violations.append(
            f"{filename}:{call.lineno}: logger.exception emits raw "
            f"traceback; use log_exception_summary()")
        return
    line = getattr(call, "lineno", 0)
    if not call.args:
        return
    msg = call.args[0]
    extra_args = list(call.args[1:])
    extra_kwargs = [
        kw for kw in call.keywords
        if kw.arg not in ("exc_info", "stack_info", "stacklevel")
    ]

    if isinstance(msg, ast.Constant) and isinstance(msg.value, str):
        if _format_has_raw_repr(msg.value):
            violations.append(
                f"{filename}:{line}: %r/%a raw repr is forbidden in logs")
        checked = extra_args + [kw.value for kw in extra_kwargs]
        for expr in checked:
            if not _is_safe_expr(expr):
                violations.append(
                    f"{filename}:{line}: sensitive or raw expression in "
                    f"logger argument")
                break
            if _references_raw_exception(expr, exc_names):
                violations.append(
                    f"{filename}:{line}: raw exception value in logger "
                    f"argument; use safe_exception_summary()")
                break
    elif isinstance(msg, ast.JoinedStr):
        # f-string message: only safe structural interpolations allowed.
        for part in msg.values:
            if not isinstance(part, ast.FormattedValue):
                continue
            if not _is_safe_expr(part):
                violations.append(
                    f"{filename}:{line}: sensitive f-string interpolation "
                    f"in logger message")
                break
            if _references_raw_exception(part, exc_names):
                violations.append(
                    f"{filename}:{line}: raw exception f-string "
                    f"interpolation in logger message")
                break
        for expr in extra_args + [kw.value for kw in extra_kwargs]:
            if not _is_safe_expr(expr):
                violations.append(
                    f"{filename}:{line}: sensitive logger argument")
                break
            if _references_raw_exception(expr, exc_names):
                violations.append(
                    f"{filename}:{line}: raw exception value in logger "
                    f"argument; use safe_exception_summary()")
                break
    elif (
        isinstance(msg, ast.Call)
        and isinstance(msg.func, ast.Attribute)
        and msg.func.attr == "format"
    ):
        exprs = (
            list(msg.args)
            + [kw.value for kw in msg.keywords]
            + extra_args
            + [kw.value for kw in extra_kwargs]
        )
        if any(not _is_safe_expr(expr) or
               _references_raw_exception(expr, exc_names)
               for expr in exprs):
            violations.append(
                f"{filename}:{line}: sensitive or raw exception .format() "
                f"argument in logger message")
    else:
        violations.append(
            f"{filename}:{line}: logger message must be a string literal, "
            f"controlled f-string or safe .format()")


def _is_logger_base(node):
    if isinstance(node, ast.Name) and node.id in LOGGER_NAMES:
        return True
    if isinstance(node, ast.Attribute) and node.attr == "logger":
        return True
    return False


def scan_source(source, filename="<memory>"):
    """Return human-readable violations for one Python source string."""
    tree = ast.parse(source, filename=filename)
    exc_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and node.name
    }
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "log_exception_summary":
            _check_exception_helper_call(node, filename, violations,
                                         exc_names)
            continue
        if not isinstance(func, ast.Attribute) or func.attr not in LOG_METHODS:
            continue
        if not _is_logger_base(func.value):
            continue
        _check_log_call(node, filename, violations, exc_names)
    return violations


def _production_modules(root=ROOT):
    """Collect production modules for the static redaction gate.

    Root modules exclude ``__init__.py`` and tests; plugin packages are
    scanned recursively and include every ``__init__.py`` because they
    hold implementation code (e.g. ``plugins/vision/__init__.py``).
    Test files and bytecode caches are always ignored.
    """
    root = Path(root)
    files = [
        path for path in sorted(root.glob("*.py"))
        if not path.name.startswith("test_") and path.name != "__init__.py"
    ]
    plugins_dir = root / "plugins"
    if plugins_dir.is_dir():
        for path in sorted(plugins_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            if path.name.startswith("test_"):
                continue
            files.append(path)
    return sorted(set(files))


def _check_exception_helper_call(call, filename, violations, exc_names):
    """Check ``log_exception_summary(log, msg, exc, *args)`` extra args."""
    line = getattr(call, "lineno", 0)
    if len(call.args) > 1:
        msg = call.args[1]
        if isinstance(msg, ast.Constant) and isinstance(msg.value, str):
            if _format_has_raw_repr(msg.value):
                violations.append(
                    f"{filename}:{line}: %r/%a raw repr is forbidden in "
                    f"log_exception_summary message")
        elif isinstance(msg, ast.JoinedStr):
            for part in msg.values:
                if isinstance(part, ast.FormattedValue) and (
                        not _is_safe_expr(part)
                        or _references_raw_exception(part, exc_names)):
                    violations.append(
                        f"{filename}:{line}: sensitive or raw exception "
                        f"f-string in log_exception_summary message")
                    break
    extra = list(call.args[3:]) + [
        kw.value for kw in call.keywords if kw.arg not in ("exc_info",)]
    for expr in extra:
        if not _is_safe_expr(expr):
            violations.append(
                f"{filename}:{line}: sensitive or raw expression in "
                f"log_exception_summary argument")
            break
        if _references_raw_exception(expr, exc_names):
            violations.append(
                f"{filename}:{line}: raw exception value in "
                f"log_exception_summary argument")
            break


class TestLogRedactionStaticGate(unittest.TestCase):
    def test_scanner_catches_injected_violations(self):
        bad_samples = [
            'logger.info("sender=%s", sender[:8])',
            'logger.info("title=%r", title[:40])',
            'logger.info(f"{content}")',
            'logger.info("query={}".format(query))',
            'logger.info("x=%s", record.get("sender_openid"))',
            'logger.info("x=%s", self.nickname)',
            'logger.info("x=%s", old["text"])',
            'logger.info("x=%s", raw)',
            'logger.info(content)',
            'logger.warning("chat=%s", chat_id)',
            'logger.info("x=%s", snap["mood"])',
            'logger.info("x=%s", msg_id)',
            'logger.info("x=%s", record.get("msg_id"))',
            'logger.info("x=%s", reply)',
            'logger.info("x=%s", path.stem)',
            'logger.info("x=%s", path.name)',
            'logger.info("x=%s", out_path.name)',
            'logger.error("moved to %s", dest)',
            'logger.warning("queue file %s unreadable", self.path.name)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' log_exception_summary(logger, "failed", exc, path.name)',
            'logger.info(f"id={sender!r}")',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning("failed: %s", exc)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning("failed: %s", str(exc))',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning(f"failed: {exc}")',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning("failed: {}".format(exc))',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning("failed: %s", exc.args)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.exception("failed")',
            'try:\n x()\nexcept Exception as exc:\n'
            ' log_exception_summary(logger, "failed for %s", exc, msg_id)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' log_exception_summary(logger, "failed for %s", exc,'
            ' record.get("msg_id"))',
        ]
        for sample in bad_samples:
            with self.subTest(sample=sample):
                self.assertTrue(
                    scan_source(sample, "injected.py"),
                    f"gate failed to flag injected sample: {sample}")

    def test_scanner_allows_structural_whitelist(self):
        good_samples = [
            'logger.info("sender_len=%d sender_fp=%s", '
            'len(sender), _id_digest(sender))',
            'logger.info("text_len=%d present=%s", len(text), bool(text))',
            'logger.info("scope_kind=%s chat_fp=%s", '
            '_scope_kind(scope), _id_digest(chat_id))',
            'logger.info("%s", type(exc).__name__)',
            'logger.info("scene=%s source=%s", '
            'record["scene"], hit.get("source"))',
            'logger.info(f"ok len={len(sender)}")',
            'logger.info("ok len={}".format(len(sender)))',
            'logger.info("error=%s", type(exc).__name__, exc_info=True)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' error_type, error_summary = safe_exception_summary(exc)\n'
            ' logger.warning("failed error_type=%s summary=%s",'
            ' error_type, error_summary)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning("failed %s", type(exc).__name__)',
            'try:\n x()\nexcept Exception as exc:\n'
            ' logger.warning("failed %s", safe_exception_summary(exc))',
            'try:\n x()\nexcept Exception as exc:\n'
            ' log_exception_summary(logger, "failed %s", exc, "step")',
            'logger.info("msg_fp=%s msg_len=%d", '
            '_id_digest(msg_id), len(str(msg_id or "")))',
            'logger.info("reply_len=%d", len(str(reply or "")))',
            'logger.info("inbox sweep: msg_fp=%s msg_len=%d",'
            ' _id_digest(path.stem), len(path.stem))',
            'logger.warning("queue file file_fp=%s corrupt",'
            ' _id_digest(path.name))',
            'logger.warning("queue file file_fp=%s",'
            ' _id_digest(self.path.name))',
            'try:\n x()\nexcept Exception as exc:\n'
            ' log_exception_summary(logger, "failed for msg_fp=%s", exc,'
            ' _id_digest(msg_id))',
            'try:\n x()\nexcept Exception as exc:\n'
            ' log_exception_summary(logger, "flush failed file_fp=%s", exc,'
            ' _id_digest(self.path.name))',
        ]
        for sample in good_samples:
            with self.subTest(sample=sample):
                self.assertEqual(scan_source(sample, "safe.py"), [])

    def test_production_modules_are_clean(self):
        files = _production_modules(ROOT)
        rels = {str(path.relative_to(ROOT)) for path in files}
        for required in (
            "daemon.py", "features.py", "plugins/__init__.py",
            "plugins/judges_impl.py", "plugins/vision/__init__.py",
            "plugins/card/__init__.py", "plugins/media/__init__.py",
        ):
            self.assertIn(required, rels)
        violations = []
        for path in files:
            rel = str(path.relative_to(ROOT))
            violations.extend(scan_source(
                path.read_text(encoding="utf-8"), rel))
        self.assertEqual(
            violations, [],
            "Sensitive values must be logged only as counts/booleans/"
            "digests:\n" + "\n".join(violations))

    def test_scanner_covers_plugin_subpackages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "plugins" / "vision"
            sub.mkdir(parents=True)
            bad = sub / "__init__.py"
            bad.write_text(
                'logger.info("x=%s", sender[:8])\n', encoding="utf-8")
            (sub / "test_ignored.py").write_text(
                'logger.info("x=%s", sender[:8])\n', encoding="utf-8")
            cache = sub / "__pycache__"
            cache.mkdir()
            (cache / "cached.py").write_text(
                'logger.info("x=%s", sender[:8])\n', encoding="utf-8")
            files = _production_modules(root)
            rels = {str(path.relative_to(root)) for path in files}
            self.assertIn("plugins/vision/__init__.py", rels)
            self.assertNotIn("plugins/vision/test_ignored.py", rels)
            self.assertNotIn("plugins/vision/__pycache__/cached.py", rels)
            violations = []
            for path in files:
                violations.extend(scan_source(
                    path.read_text(encoding="utf-8"),
                    str(path.relative_to(root))))
            self.assertTrue(any(
                "plugins/vision/__init__.py" in item
                for item in violations))
            self.assertFalse(any(
                "test_ignored" in item or "cached.py" in item
                for item in violations))


class TestExceptionSummaryRuntime(unittest.TestCase):
    def test_exception_summary_scrubs_and_bounds(self):
        class ProviderBoom(RuntimeError):
            pass

        raw = ProviderBoom(
            "request failed https://api.example.com/v1/x?access_token=TOPSECRET "
            "Authorization: Bearer abc.def.ghi password=hunter2\n"
            + ("payload " * 80))
        error_type, summary = features.safe_exception_summary(raw)
        self.assertEqual(error_type, "ProviderBoom")
        self.assertIn("<url>", summary)
        self.assertNotIn("https://", summary)
        for leaked in ("TOPSECRET", "abc.def.ghi", "hunter2"):
            self.assertNotIn(leaked, summary)
        self.assertNotIn("\n", summary)
        self.assertLessEqual(len(summary), 160)
        self.assertEqual(features._safe_media_archive_error(raw),
                         (error_type, summary))

    def test_exception_summary_handles_url_strings_and_types(self):
        error_type, summary = features.safe_exception_summary(
            "https://host.example/path?token=TOPSECRET")
        self.assertEqual(error_type, "Error")
        self.assertNotIn("TOPSECRET", summary)
        self.assertEqual(summary, "<url>")
        self.assertEqual(
            features.safe_exception_summary(
                "FetchError: bad https://host.example/p?key=SECRET"),
            ("FetchError", "bad <url>"))
        self.assertEqual(features.safe_exception_summary(None),
                         ("Error", ""))

    def test_log_exception_summary_scrubs_background_failure(self):
        raw = RuntimeError(
            "loop failed https://api.example.com/x?token=SECRET123 "
            "Authorization: Bearer tok.abc.def body=private-message")
        with self.assertLogs(features.logger, level="ERROR") as logs:
            features.log_exception_summary(
                features.logger, "background loop failed", raw)
        out = "\n".join(logs.output)
        self.assertIn("RuntimeError", out)
        self.assertIn("background loop failed", out)
        self.assertIn("<url>", out)
        self.assertNotIn("SECRET123", out)
        self.assertNotIn("tok.abc.def", out)
        self.assertNotIn("private-message", out)
        self.assertNotIn("Traceback", out)

    def test_gateway_fatal_redacts_log_and_disconnect_detail(self):
        recorded = []

        def capture(kind, detail=""):
            recorded.append((kind, detail))

        payload = "https://gateway.example/ws?token=RAWTOK"
        with patch.object(daemon, "_record_disconnect",
                          side_effect=capture):
            with self.assertLogs(daemon.logger, level="ERROR") as logs:
                daemon._gateway_fatal(1006, payload)
        self.assertEqual(len(recorded), 1)
        kind, detail = recorded[0]
        self.assertEqual(kind, "gateway_fatal")
        combined = "\n".join(logs.output) + "\n" + detail
        self.assertNotIn("RAWTOK", combined)
        self.assertNotIn("https://", combined)
        self.assertIn("<url>", combined)


class TestPluginManifestLogRuntime(unittest.TestCase):
    def test_bad_manifest_emits_fixed_failure_event_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "broken"
            plugin_dir.mkdir()
            (plugin_dir / "plugin.json").write_text(
                "{}", encoding="utf-8")
            raw = RuntimeError(
                "bad https://example.invalid/manifest?token=SECRET123 "
                "body=private-plugin-data")
            with patch.object(plugins.json, "loads", side_effect=raw):
                with self.assertLogs(plugins.logger,
                                     level="WARNING") as logs:
                    self.assertEqual(plugins.discover(Path(tmp)), [])
            out = "\n".join(logs.output)
            self.assertIn(
                "plugin_event stage=discover category=manifest_invalid "
                "plugin=broken index=0", out)
            self.assertNotIn("SECRET123", out)
            self.assertNotIn("private-plugin-data", out)
            self.assertNotIn("https://", out)
            self.assertNotIn("RuntimeError", out)

    def test_non_dict_manifest_is_isolated_as_fixed_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "vision"
            plugin_dir.mkdir()
            (plugin_dir / "plugin.json").write_text(
                '["SECRET_LIST_ITEM"]', encoding="utf-8")
            with self.assertLogs(plugins.logger, level="WARNING") as logs:
                self.assertEqual(plugins.discover(Path(tmp)), [])
            out = "\n".join(logs.output)
            self.assertIn(
                "plugin_event stage=discover category=manifest_invalid "
                "plugin=vision index=0", out)
            self.assertNotIn("SECRET_LIST_ITEM", out)

    def test_unsafe_plugin_dir_name_uses_ordinal_not_raw_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "Bad Secret Name"
            plugin_dir.mkdir()
            (plugin_dir / "plugin.json").write_text("{bad json", encoding="utf-8")
            with self.assertLogs(plugins.logger, level="WARNING") as logs:
                self.assertEqual(plugins.discover(Path(tmp)), [])
            out = "\n".join(logs.output)
            self.assertIn(
                "plugin_event stage=discover category=manifest_invalid "
                "plugin=- index=0", out)
            self.assertNotIn("Bad Secret Name", out)

    def test_load_failures_emit_fixed_events_without_exception_text(self):
        saved = dict(plugins._LOADED)
        try:
            bad_meta = [
                {"name": "vision", "priority": 1},
                {"name": "media", "priority": 2},
                {"name": "card", "priority": 3},
            ]
            raw = RuntimeError(
                "load failed https://example.invalid/path?token=SECRET123")
            with patch.object(plugins, "discover", return_value=bad_meta), \
                    patch.object(plugins.importlib, "import_module",
                                 side_effect=raw):
                with self.assertLogs(plugins.logger,
                                     level="WARNING") as logs:
                    plugins.load_plugins(force=True)
                out = "\n".join(logs.output)
            self.assertIn(
                "plugin_event stage=load category=import_failed "
                "plugin=vision index=0", out)
            self.assertIn("plugin=media index=1", out)
            self.assertIn("plugin=card index=2", out)
            self.assertNotIn("SECRET123", out)
            self.assertNotIn("https://", out)
            self.assertNotIn("RuntimeError", out)
            self.assertIn(("vision", "failed"), plugins.load_report())

            compatible = [{"name": "vision", "priority": 1,
                           "bridge_version": ">=99"}]
            with patch.object(plugins, "discover", return_value=compatible):
                with self.assertLogs(plugins.logger,
                                     level="WARNING") as logs:
                    plugins.load_plugins(force=True)
                out = "\n".join(logs.output)
            self.assertIn(
                "plugin_event stage=load category=incompatible "
                "plugin=vision index=0", out)
            self.assertNotIn(">=99", out)
        finally:
            plugins._LOADED.clear()
            plugins._LOADED.update(saved)


class TestMessageIdentifierLogRuntime(unittest.TestCase):
    def test_dsml_leak_logs_digest_len_and_call_classes(self):
        raw_id = "MSGID_" + "A" * 48
        calls = [
            {"function": {"name": "web_search"}},
            {"function": {"name": "bad name " + raw_id}},
        ]
        with self.assertLogs(daemon.logger, level="WARNING") as logs:
            daemon._log_dsml_leak(raw_id, calls)
        out = "\n".join(logs.output)
        self.assertNotIn(raw_id, out)
        self.assertNotIn("MSGID_", out)
        self.assertIn("msg_fp=" + daemon._id_digest(raw_id), out)
        self.assertIn(f"msg_len={len(raw_id)}", out)
        self.assertIn("parsed 2 call(s)", out)
        self.assertIn("web_search", out)
        self.assertIn("other", out)
        self.assertEqual(len(daemon._id_digest(raw_id)), 8)

    def test_queue_file_logs_redact_fingerprint_and_quarantine_path(self):
        raw_id = "ROBOT1.0_" + "Q" * 48
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / "outbox"
            queue.mkdir()
            done = root / "done"
            path = queue / f"{raw_id}.json"
            path.write_text("{broken", encoding="utf-8")
            now = time.time()
            os.utime(path, (now - 60, now - 60))
            with self.assertLogs(features.logger, level="ERROR") as logs:
                self.assertIsNone(features.read_queue_json(
                    path, done, grace_seconds=5.0, now=now))
            out = "\n".join(logs.output)
            self.assertIn("queue file", out)
            self.assertIn("file_fp=" + features._id_digest(path.name), out)
            self.assertIn("moved to quarantine", out)
            self.assertNotIn(raw_id, out)
            self.assertNotIn("ROBOT1.0_", out)
            self.assertNotIn(str(done), out)

    def test_queue_unreadable_and_failed_quarantine_redact_filename(self):
        raw_id = "ROBOT1.0_" + "U" * 48
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_dir = root / f"{raw_id}.json"
            bad_dir.mkdir()
            with self.assertLogs(features.logger, level="WARNING") as logs:
                self.assertIsNone(features.read_queue_json(
                    bad_dir, root / "done"))
            out = "\n".join(logs.output)
            self.assertIn("unreadable", out)
            self.assertIn("file_fp=" + features._id_digest(bad_dir.name), out)
            self.assertNotIn(raw_id, out)
            self.assertNotIn("ROBOT1.0_", out)

            corrupt = root / f"{raw_id}.corrupt.json"
            corrupt.write_text("{broken", encoding="utf-8")
            now = time.time()
            os.utime(corrupt, (now - 60, now - 60))
            with patch.object(features.os, "replace",
                              side_effect=OSError("replace failed")):
                with self.assertLogs(features.logger,
                                     level="WARNING") as logs:
                    self.assertIsNone(features.read_queue_json(
                        corrupt, root / "done", grace_seconds=5.0, now=now))
            out = "\n".join(logs.output)
            self.assertIn("quarantine failed", out)
            self.assertIn("file_fp=" + features._id_digest(corrupt.name), out)
            self.assertNotIn(raw_id, out)
            self.assertNotIn("ROBOT1.0_", out)


if __name__ == "__main__":
    unittest.main()
