#!/usr/bin/env python3
"""Static gate against sensitive values in production logger calls.

The bridge handles QQ openids, group ids, nicknames, message bodies,
memory text, captions, titles and queries.  Logs are diagnostic only:
they may carry counts, booleans, coarse kinds and irreversible short
fingerprints, never raw identifiers or content.  This gate parses the
production modules with ``ast`` and rejects logger interpolation that
contains a sensitive expression or a lossy raw slice.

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
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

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
    "user", "raw", "body",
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


def _check_log_call(call, filename, violations):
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
        for expr in extra_args + [kw.value for kw in extra_kwargs]:
            if not _is_safe_expr(expr):
                violations.append(
                    f"{filename}:{line}: sensitive logger argument")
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
        if any(not _is_safe_expr(expr) for expr in exprs):
            violations.append(
                f"{filename}:{line}: sensitive .format() argument in "
                f"logger message")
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
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in LOG_METHODS:
            continue
        if not _is_logger_base(func.value):
            continue
        _check_log_call(node, filename, violations)
    return violations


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
            'logger.info(f"id={sender!r}")',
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
        ]
        for sample in good_samples:
            with self.subTest(sample=sample):
                self.assertEqual(scan_source(sample, "safe.py"), [])

    def test_production_modules_are_clean(self):
        files = sorted(ROOT.glob("*.py")) + sorted(
            (ROOT / "plugins").glob("*.py"))
        files = [
            p for p in files
            if not p.name.startswith("test_")
            and p.name != "__init__.py"
        ]
        self.assertIn(ROOT / "daemon.py", files)
        self.assertIn(ROOT / "features.py", files)
        violations = []
        for path in files:
            rel = str(path.relative_to(ROOT))
            violations.extend(scan_source(
                path.read_text(encoding="utf-8"), rel))
        self.assertEqual(
            violations, [],
            "Sensitive values must be logged only as counts/booleans/"
            "digests:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
