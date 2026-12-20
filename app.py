if __name__ != "qq_bridge_app":
    from bootstrap import main
    raise SystemExit(main())
import os, threading
os.umask(0o077)  # state files 0600 / dirs 0700 by default
try:
    os.nice(0)  # Altare: no CPU-second quota, judge needs CPU
except OSError:
    pass  # priority is an optimisation, never a startup blocker
for _v in ("OMP_NUM_THREADS","OPENBLAS_NUM_THREADS","MKL_NUM_THREADS"):
    os.environ.setdefault(_v,"2")

# Crash evidence (2026-12-15): faulthandler + excepthooks -> state/crash.log
import faulthandler, traceback, time as _time, json as _json
os.makedirs("state", exist_ok=True)
_crash_fh = open("state/crash.log", "a", buffering=1)
faulthandler.enable(file=_crash_fh)
def _excepthook(t, v, tb):
    _crash_fh.write(f"[{_time.strftime('%F %T')}] uncaught:\n")
    traceback.print_exception(t, v, tb, file=_crash_fh)
import sys as _sys
_sys.excepthook = _excepthook
threading.excepthook = lambda a: _excepthook(a.exc_type, a.exc_value, a.exc_traceback)
# Unclean-exit detection: previous heartbeat exists but no clean marker
try:
    _hb = _json.load(open("state/heartbeat.json"))
    _age = _time.time() - float(_hb.get("ts", 0))
    if 0 < _age < 86400 and not os.path.exists("state/clean_exit"):
        _crash_fh.write(f"[{_time.strftime('%F %T')}] previous run ended uncleanly "
                        f"(last heartbeat {_age:.0f}s ago, pid {_hb.get('pid')}); "
                        f"suspect OOM/kill/platform restart\n")
    if os.path.exists("state/clean_exit"):
        os.remove("state/clean_exit")
except (OSError, ValueError):
    pass  # crash evidence is best-effort; a bad heartbeat file
    # must not stop the bridge from starting
# Health root (GET /) + feedback connector API for Muse on the same
# port: GET /api/status, GET /api/feedback, POST /api/feedback/ack.
# Bearer token from env FEEDBACK_API_TOKEN (.env); unset token or
# config feedback_api_enabled=false -> /api/* is 403, health root
# unchanged.  Altare Network maps an extra HTTPS domain onto this.
from http.server import ThreadingHTTPServer
from pathlib import Path as _Path
try:
    from features import secure_state_permissions as _secure_state
    _secure_state(_Path("state"))
except Exception:
    pass
try:
    from features import make_feedback_api_handler as _make_api
    _api_enabled = True
    _usage_enabled = True
    _usage_tz = "Asia/Shanghai"
    try:
        _cfg = _json.load(open("config.json"))
        _api_enabled = bool(_cfg.get("feedback_api_enabled", True))
        _usage_enabled = bool(_cfg.get("usage_ledger_enabled", True))
        _usage_tz = str(_cfg.get("timezone_default")
                        or "Asia/Shanghai")
    except (OSError, ValueError):
        pass  # config unreadable -> API defaults; daemon reports
        # the real config error on its own load path
    H = _make_api(_Path("state"),
                  token=os.environ.get("FEEDBACK_API_TOKEN", ""),
                  enabled=_api_enabled,
                  usage_enabled=_usage_enabled,
                  usage_timezone=_usage_tz)
except Exception:
    # Health root must survive a broken features import, otherwise
    # the watchdog cannot tell "API down" from "bridge dead".
    from http.server import BaseHTTPRequestHandler
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body=b"qq-bridge alive"
            self.send_response(200); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self,*a): pass
def start_health():
    port = int(os.environ.get('PORT', '8000'))
    host = os.environ.get("QQ_BRIDGE_BIND_HOST", "127.0.0.1")
    try:
        server = ThreadingHTTPServer((host, port), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    except OSError as exc:
        _crash_fh.write(f"[{_time.strftime('%F %T')}] health port {port} unavailable ({exc}); continuing without it\n")
# authoritative pid file (watchdog/updater kill by this)
try:
    open("state/bridge.pid","w").write(str(os.getpid()))
except OSError:
    pass  # watchdog falls back to process scan; see watchdog.sh
import daemon, asyncio, sys
sys.exit(asyncio.run(daemon.main(start_health=start_health)))
