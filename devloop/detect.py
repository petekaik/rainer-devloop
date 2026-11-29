"""Deterministic prod detection: read-only snapshot of the container -> incidents. No LLM."""
import json
import re
import socket
import subprocess
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta

OPS_HEALTH_MAX_AGE = timedelta(hours=2)
SHORT_UPTIME_S = 600

# Runs on prod over `ssh <host> python3 -`. Read-only: never writes. Each source in its own try.
SNAPSHOT_SCRIPT = r'''
import json, os, re, shutil, subprocess
from datetime import datetime, timedelta
D = "/srv/agent"
out = {"jobs": [], "gateway": {"svstat": "", "state": None}, "errors": [], "incidents": [], "ops_health": None}
now = datetime.now()  # container-local, same clock as the log stamps
cut = now - timedelta(hours=24)
try:
    j = json.load(open(D + "/cron/jobs.json"))
    j = j["jobs"] if isinstance(j, dict) else j
    keys = ("name", "enabled", "last_status", "last_error", "last_delivery_error", "last_run_at")
    for x in j:
        r = {k: x.get(k) for k in keys}
        for k in ("last_error", "last_delivery_error"):
            if isinstance(r[k], str):
                r[k] = r[k][:2000]
        out["jobs"].append(r)
except Exception:
    pass
try:
    sv = "/package/admin/s6/command/s6-svstat"
    if not os.path.exists(sv):
        sv = shutil.which("s6-svstat") or sv
    out["gateway"]["svstat"] = subprocess.run([sv, "/run/service/gateway-default"], capture_output=True, text=True, timeout=10).stdout.strip()
except Exception:
    pass
try:
    out["gateway"]["state"] = json.load(open(D + "/gateway_state.json"))
except Exception:
    pass
try:
    pat = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ ERROR ")
    keep = []
    for line in open(D + "/logs/errors.log", errors="replace"):
        m = pat.match(line)
        if m and datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") >= cut:
            keep.append(line.rstrip("\n")[:500])
    out["errors"] = keep[-200:]
except Exception:
    pass
try:
    keep = []
    for line in open(D + "/.personal-rainer/logs/incidents.jsonl", errors="replace"):
        line = line.strip()
        try:
            ts = json.loads(line).get("ts")
            if ts and datetime.fromisoformat(ts).replace(tzinfo=None) < cut:
                continue
        except Exception:
            pass
        if line:
            keep.append(line[:1000])
    out["incidents"] = keep[-50:]
except Exception:
    pass
try:
    out["ops_health"] = json.load(open(D + "/.personal-rainer/derived/ops_health.json"))
except Exception:
    pass
print(json.dumps(out))
'''


@dataclass(frozen=True)
class Incident:
    fp: str
    title: str
    body: str
    labels: tuple[str, ...]


_SECRETS = re.compile(
    r"-----BEGIN [^-]+-----.*?-----END [^-]+-----"
    r"|Bearer\s+\S+"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|xox[bp]-[A-Za-z0-9-]{10,}"
    r"|ya29\.[\w-]{10,}"
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|AIza[A-Za-z0-9_-]{20,}"
    r"|M[A-Za-z0-9]{23,}\.[\w-]{6}\.[\w-]{27,}",
    re.S,
)
# (pattern, replacement) keeping the key name where there is one
_KEYED = [
    (re.compile(r"(://)[^/\s:@]+:[^@\s/]+@"), r"\1[redacted]@"),
    (re.compile(r"(?i)([?&](?:key|token|sig|signature|api_key|secret)=)[^&\s]+"), r"\1[redacted]"),
    (re.compile(r"(?i)(\b[\w-]*(?:key|token|secret|passw(?:or)?d|pwd|auth)[\w-]*\s*[=:]\s*)[^\s&]+"), r"\1[redacted]"),
]


def redact(text: str, limit: int = 1500) -> str:
    text = _SECRETS.sub("[redacted]", text or "")
    for pat, rep in _KEYED:
        text = pat.sub(rep, text)
    return text[:limit] + "…" if len(text) > limit else text


def snapshot(ssh: str, timeout: int = 60) -> dict | None:
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh, "python3", "-"],
                           input=SNAPSHOT_SCRIPT, capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return None


def probe(host: str | None, timeout: int = 5) -> dict:
    if host is None:
        return {"ssh": True, "http": None, "detail": "no host configured"}
    detail = []
    try:
        socket.create_connection((host, 2222), timeout=timeout).close()
        ssh = True
    except OSError as e:
        ssh = False
        detail.append(f"tcp 2222: {e}")
    try:
        with urllib.request.urlopen(f"http://{host}:8642/health", timeout=timeout) as r:
            http = r.status == 200 and json.load(r).get("status") == "ok"
        if not http:
            detail.append("health not ok")
    except Exception as e:
        http = False
        detail.append(f"http 8642: {e}")
    return {"ssh": ssh, "http": http, "detail": "; ".join(detail)}


def _inc(fp, title, body, labels):
    return Incident(fp, title, f"{body}\n\n<!-- devloop:fp={fp} -->", ("type:ops",) + tuple(labels))


_ERR = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ ERROR (\S+?):?\s")
_UP = re.compile(r"up \(pid \d+.*?\) (\d+) seconds")


def incidents_from(snap, conn, now, prev_gateway_short):
    if not conn.get("ssh") or conn.get("http") is False or snap is None:
        return [_inc("conn:container", "ops: prod container unreachable",
                     f"ssh={conn.get('ssh')} http={conn.get('http')}\n{redact(conn.get('detail', ''))}",
                     ("needs:user", "prio:P0"))], False

    out, oh_gw_bad = [], None
    jobs, gw = snap.get("jobs") or [], snap.get("gateway") or {}
    oh = snap.get("ops_health")
    if oh:
        try:
            age = now - datetime.fromisoformat(oh["generated_at"])  # naive -> TypeError -> stale
        except (KeyError, ValueError, TypeError):
            age = None
        if age is not None and age < OPS_HEALTH_MAX_AGE:
            jobs = oh.get("jobs") or jobs
            ohg = oh.get("gateway")
            if isinstance(ohg, dict) and "svstat" in ohg:  # synthetic shape
                gw = ohg
            elif isinstance(ohg, dict) and ohg.get("state") not in (None, "ok"):
                oh_gw_bad = str(ohg.get("detail"))  # real shape: {"state": "ok"|..., "detail": str}
        else:
            out.append(_inc("ops-health:stale", "ops: ops_health.json is stale",
                            f"generated_at: {oh.get('generated_at')}", ("agent:auto", "prio:P2")))

    for j in jobs:
        if not j.get("enabled", True):
            continue
        n = j.get("name")
        for fp, bad, what in ((f"job:{n}:error", j.get("last_status") == "error", j.get("last_error")),
                              (f"job:{n}:delivery", j.get("last_delivery_error"), j.get("last_delivery_error"))):
            if bad:
                out.append(_inc(fp, f"ops: cron job {n} is failing",
                                f"last_run_at: {j.get('last_run_at')}\n\n```\n{redact(str(what or ''))}\n```",
                                ("agent:auto", "prio:P2")))

    sv = gw.get("svstat") or ""
    m = _UP.search(sv)
    short = m is not None and int(m.group(1)) < SHORT_UPTIME_S
    down = sv.startswith("down")
    st = gw.get("state")
    state = st.get("gateway_state") if isinstance(st, dict) else None
    if (short and prev_gateway_short) or down or (state is not None and state != "running") or oh_gw_bad:
        out.append(_inc("gateway:crashloop", "ops: gateway is crash-looping",
                        f"svstat: {redact(sv)}\ngateway_state: {state}\nops_health: {redact(oh_gw_bad or '')}", ("agent:claude", "prio:P1")))

    groups: dict[str, list[str]] = {}
    for line in snap.get("errors") or []:
        e = _ERR.match(line)
        if e and "discord.client: Attempting a reconnect" not in line:
            groups.setdefault(e.group(1), []).append(line)
    for lg, lines in groups.items():
        sample = "\n".join(redact(x, 300) for x in lines[:5])
        out.append(_inc(f"errors:{lg}", f"ops: {len(lines)} ERROR lines from {lg} in 24h",
                        f"count: {len(lines)}\n\n```\n{sample}\n```", ("agent:auto", "prio:P3")))

    for line in snap.get("incidents") or []:
        try:
            d = json.loads(line)
        except ValueError:
            d = {"raw": line}
        key = d.get("job") or d.get("script") or "unknown"
        out.append(_inc(f"wrapper:{key}", f"ops: wrapper incident from {key}",
                        f"```\n{redact(line)}\n```", ("agent:auto", "prio:P2")))

    seen, uniq = set(), []
    for i in out:
        if i.fp not in seen:
            seen.add(i.fp)
            uniq.append(i)
    return uniq, short or down
