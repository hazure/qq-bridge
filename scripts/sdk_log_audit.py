"""Read-only audit of installed qqbot_agent_sdk logger templates.

Only emits module names, line numbers and fixed categories. Source snippets,
format templates, argument names and runtime values are never printed.
"""
import argparse
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SDK_MODULE = "qqbot_agent_sdk"
LOGGER_METHODS = {
    "debug", "info", "warning", "error", "exception", "critical",
}
HIGH_CATEGORIES = (
    "dynamic_format",
    "repr_format",
    "sensitive_field",
    "sensitive_argument",
    "parse_error",
)

_SENSITIVE_FIELD_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"(token|secret|password|passwd|credential|authorization|openid|appid|"
    r"session(?:_id|_key)?|task_id|upload_id|msg_id|chat_id|trace_id|"
    r"request_id|etag|file(?:name|_name)?|path|url|uri|content|message|"
    r"text|transcript|payload|raw|body|base|base_url|first_20_bytes|"
    r"response|result|data|bytes|cookie|header|query)"
    r"\s*[=:]\s*%"
)
_SENSITIVE_ARG_RE = re.compile(
    r"(?i)(?:^|_)(raw|payload|body|content|text|message|messages|transcript|"
    r"token|secret|password|passwd|credential|authorization|auth|openid|"
    r"appid|session(?:_id|_key)?|task_id|upload_id|msg_id|chat_id|trace_id|"
    r"request_id|etag|file(?:name|_name)?|path|url|uri|cookie|header|query|"
    r"data|bytes|response|result)(?:$|_)"
)
_REPR_RE = re.compile(r"(?<!%)%r")
_SAFE_MODULE_RE = re.compile(r"^[A-Za-z0-9_./-]{1,120}$")

# Fingerprints (module + category + format template) of the 33 templates in
# the pinned qqbot-agent-sdk==1.2.2 install that look sensitive (repr_format,
# sensitive_field or sensitive_argument) and are already covered by the
# runtime SDK log redaction filter in daemon.py (_redact_sdk_log_text /
# _SDKLogRedactionFilter + payload patterns). A new/changed template that
# still looks sensitive must be reviewed and either handled by the runtime
# filter or added here with a comment explaining the coverage.
COVERED_FINGERPRINTS = frozenset({
    "054ec846b694023c", "099a54be40b9b8a7", "0e7dd2d7ae07a0c0",
    "115310972dedd324", "20ec63065f115098", "2a3111849bb5148e",
    "2ecdf8c015bdfb2c", "355af30023fdac89", "37150294c9f86d1b",
    "3b1738868dbe16bd", "3b6663aa843786b1", "3bea912b86920753",
    "4950913aca0481d0", "563c49b69cd48865", "636994c420e65e58",
    "7a69f217d30cee22", "7fbb84c8708bd26e", "99d41392708e826f",
    "9d6067584a899e14", "9d7d1c0dc6e010f9", "a5d3caddd10d78a9",
    "aa24652ef9eca8c1", "ad12e18ed788b9b4", "bd83f4530e1eddcc",
    "cbf021cc14201f12", "d099c561a78f52bc", "d33a37bbbabc37a3",
    "d7daeffc3b6fb350", "dab04200532fee76", "dd86c03dbd374c73",
    "e4b7f9db9f826767", "f95ab661c2963dde", "fbe3a299f7d6c43f",
})


def _fingerprint(module, category, fmt):
    raw = f"{module}\0{category}\0{fmt}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _safe_module_name(path, root):
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        return "other.py"
    if (".." in rel.split("/") or rel.startswith("/")
            or not _SAFE_MODULE_RE.fullmatch(rel)):
        return "other.py"
    return rel


def _parse_source(path, tree):
    aliases = {"logger"}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        value = node.value
        if not isinstance(value, ast.Call) or not isinstance(
                value.func, ast.Attribute):
            continue
        func = value.func
        if (isinstance(func.value, ast.Name) and func.value.id == "logging"
                and func.attr == "getLogger"):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or not isinstance(
                func.value, ast.Name):
            continue
        if func.value.id not in aliases:
            continue
        attr = func.attr
        if attr not in LOGGER_METHODS and attr != "log":
            continue
        if attr == "log":
            if len(node.args) < 2:
                calls.append((node.lineno, None, []))
                continue
            template_node = node.args[1]
            value_nodes = list(node.args[2:])
        else:
            if not node.args:
                calls.append((node.lineno, None, []))
                continue
            template_node = node.args[0]
            value_nodes = list(node.args[1:])
        if isinstance(template_node, ast.Constant) and isinstance(
                template_node.value, str):
            calls.append((node.lineno, template_node.value, value_nodes))
        else:
            calls.append((node.lineno, None, value_nodes))
    return calls


def _terminal_names(node):
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [node.attr]
    if isinstance(node, ast.Subscript):
        return _terminal_names(node.value)
    if isinstance(node, ast.Starred):
        return _terminal_names(node.value)
    if isinstance(node, ast.UnaryOp):
        return _terminal_names(node.operand)
    if isinstance(node, ast.BinOp):
        return _terminal_names(node.left) + _terminal_names(node.right)
    return []


def _sensitive_argument(values):
    for node in values:
        for name in _terminal_names(node):
            cleaned = name.strip("_")
            if _SENSITIVE_ARG_RE.search(cleaned):
                return True
    return False


def _classify_call(template, value_nodes):
    if template is None:
        return "dynamic_format"
    if _REPR_RE.search(template):
        return "repr_format"
    if _SENSITIVE_FIELD_RE.search(template):
        return "sensitive_field"
    if _sensitive_argument(value_nodes):
        return "sensitive_argument"
    return None


def audit_sdk(sdk_path):
    root = Path(sdk_path)
    findings = []
    covered = {}
    module_count = 0
    call_count = 0
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        module = _safe_module_name(path, root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", 0) or 0
            findings.append({
                "module": module,
                "line": int(line),
                "category": "parse_error",
            })
            continue
        module_count += 1
        for line, template, values in _parse_source(path, tree):
            call_count += 1
            category = _classify_call(template, values)
            if category is None:
                continue
            fingerprint = _fingerprint(module, category, template or "")
            if fingerprint in COVERED_FINGERPRINTS:
                covered[category] = covered.get(category, 0) + 1
                continue
            findings.append({
                "module": module,
                "line": int(line),
                "category": category,
            })
    findings.sort(key=lambda row: (
        row["module"], row["line"], row["category"]))
    covered_total = sum(covered.values())
    return {
        "available": True,
        "module_count": module_count,
        "call_count": call_count,
        "unknown_high": len(findings),
        "covered_high": covered_total,
        "covered_categories": dict(sorted(covered.items())),
        "findings": findings,
    }


def locate_sdk(explicit=None):
    if explicit:
        path = Path(explicit)
        return path if path.is_dir() else None
    try:
        spec = importlib.util.find_spec(SDK_MODULE)
    except (ImportError, ValueError):
        spec = None
    if spec and spec.submodule_search_locations:
        for location in spec.submodule_search_locations:
            path = Path(location)
            if path.is_dir():
                return path
    for env_name in (".venv", ".venv-decision"):
        lib = ROOT / env_name / "lib"
        if not lib.is_dir():
            continue
        for path in sorted(lib.glob(f"python*/site-packages/{SDK_MODULE}")):
            if path.is_dir():
                return path
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-path", help="override installed SDK directory")
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument(
        "--strict", action="store_true",
        help="exit 2 when unknown high-risk templates are found")
    args = parser.parse_args(argv)
    sdk_path = locate_sdk(args.sdk_path)
    if sdk_path is None:
        result = {"available": False, "error": "sdk_not_found"}
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print("SDK logger 审计不可用: sdk_not_found")
        return 1
    result = audit_sdk(sdk_path)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "SDK logger 审计: "
            f"modules={result['module_count']} calls={result['call_count']} "
            f"unknown_high={result['unknown_high']} "
            f"covered_high={result['covered_high']}")
        for finding in result["findings"]:
            print(
                f"FINDING module={finding['module']} "
                f"line={finding['line']} category={finding['category']}")
    if args.strict and result["unknown_high"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
