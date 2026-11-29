#!/usr/bin/env python3
"""Dev-loop CLI run by launchd every 15 min: state, guards, heartbeat, issue filing, notify, digest."""
import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import detect  # noqa: E402

HOME = Path(os.environ.get("DEVLOOP_HOME") or Path.home() / ".rainer-devloop")
ENV_FILE = Path.home() / ".config/rainer-devloop/env"
REPO = "owner/private-repo"
PROD_HEARTBEAT = "/srv/agent/.personal-rainer/derived/devloop_heartbeat.json"
SEND = ("import sys\nfrom delivery.rainer_discord_stdout import send_discord\n"
        "sys.exit(0 if send_discord(sys.stdin.read(), channel=sys.argv[1]) else 1)")
GH_ENV = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN")
MARKER = re.compile(r"devloop:fp=(\S+?) -->")
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")


def placeholder(v: str) -> bool:  # install.sh writes paste-your-token-here / paste-your-key-here
    return not v or v.startswith("paste-your-")


class GhError(Exception):
    pass


def cfg(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    try:
        for line in ENV_FILE.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() == name:
                return v.strip().strip("'\"")
    except OSError:
        pass
    return default


def _int(name: str, default: int) -> int:
    try:
        return int(cfg(name, str(default)))
    except ValueError:
        return default


def run(cmd, *, input=None, timeout=120, cwd=None, env=None) -> subprocess.CompletedProcess:
    """Own process group, so a timeout kills the whole tree (an agent's test server, npm's children)."""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE if input is not None else None, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, cwd=cwd, env=env, start_new_session=True)
    except OSError as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))
    try:
        out, err = p.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()  # not communicate(): a descendant that left the group may still hold the pipes
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def gh(*args: str, timeout: int = 60) -> str:
    # auth comes from gh's keyring; a GH_TOKEN/GITHUB_TOKEN in the env would override it, so drop them
    cmd = ["gh", *args] + (["-R", REPO] if args and args[0] in ("issue", "pr", "label") else [])
    env = {k: v for k, v in os.environ.items() if k not in GH_ENV}
    p = run(cmd, timeout=timeout, env=env)
    if p.returncode:
        raise GhError((p.stderr or p.stdout or f"exit {p.returncode}").strip())
    return p.stdout


def _first(e) -> str:
    return (str(e).splitlines() or [""])[0]


def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---- state, budget, guards ----

def load_state() -> dict:
    s = {"consecutive_failures": 0, "attempts": {}, "gateway_short": False, "last_detect": None, "last_work": None}
    try:
        s.update(json.loads((HOME / "state.json").read_text()))
    except (OSError, ValueError):
        pass
    return s


def save_state(s: dict) -> None:
    _atomic(HOME / "state.json", json.dumps(s, indent=1))


def _runs(since: datetime) -> list[dict]:
    out = []
    try:
        for line in (HOME / "runs.jsonl").read_text().splitlines():
            try:
                r = json.loads(line)
                if datetime.fromisoformat(r["ts"]) >= since:
                    out.append(r)
            except (ValueError, KeyError):
                pass
    except OSError:
        pass
    return out


def budget_ok(now) -> bool:
    return (len(_runs(now - timedelta(hours=1))) < _int("DEVLOOP_MAX_RUNS_PER_HOUR", 2)
            and len(_runs(now - timedelta(days=1))) < _int("DEVLOOP_MAX_RUNS_PER_DAY", 8))


def record_run(now, issue: int, outcome: str, **fields) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "runs.jsonl", "a") as f:
        f.write(json.dumps({"ts": now.isoformat(), "issue": issue, "outcome": outcome, **fields}) + "\n")


def note_failure(reason: str) -> None:
    s = load_state()
    s["consecutive_failures"] += 1
    save_state(s)
    if s["consecutive_failures"] >= _int("DEVLOOP_MAX_CONSECUTIVE_FAILURES", 3) and not (HOME / "HALTED").exists():
        _atomic(HOME / "HALTED", reason + "\n")
        notify(f"⛔ DEVLOOP HALTED after {s['consecutive_failures']} failures: {reason}", alert=True)


def note_success() -> None:
    s = load_state()
    s["consecutive_failures"] = 0
    save_state(s)


def heartbeat(state: str = "ok", **fields) -> None:
    hb = {"ts": _now().isoformat(), "state": state, **fields}
    text = json.dumps(hb)
    _atomic(HOME / "heartbeat.json", text)
    p = PROD_HEARTBEAT
    run(["ssh", *SSH_OPTS, cfg("RAINER_SSH", "prod-container"), f"cat > {p}.tmp && mv {p}.tmp {p}"], input=text, timeout=10)


def notify(text: str, alert: bool = False) -> bool:
    sent = False
    chan = cfg("DEVLOOP_DISCORD_CHANNEL")
    if chan:
        remote = ("cd /srv/agent/.personal-rainer && env -u RAINER_DISCORD_STDOUT /srv/agent/.personal-rainer/venv/bin/python3 -c "
                  f"{shlex.quote(SEND)} {shlex.quote(chan)}")
        sent = run(["ssh", *SSH_OPTS, cfg("RAINER_SSH", "prod-container"), remote], input=text, timeout=30).returncode == 0
    hook = cfg("DEVLOOP_DISCORD_WEBHOOK")
    if not sent and hook:
        try:
            req = urllib.request.Request(hook, json.dumps({"content": text[:2000]}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "rainer-devloop"})
            urllib.request.urlopen(req, timeout=15).close()
            sent = True
        except Exception:
            pass
    if alert or not sent:
        run(["osascript", "-e", "on run argv", "-e", "display notification (item 1 of argv) with title \"devloop\"",
             "-e", "end run", text[:200]], timeout=10)
    return sent


# ---- issue filing ----

def match_issue(inc, open_issues):
    needle = f"devloop:fp={inc.fp}"
    for i in open_issues:
        if needle in (i.get("body") or ""):
            return i
    parts = inc.fp.split(":")
    if parts[0] == "job" and len(parts) > 1:
        for i in open_issues:
            if parts[1] in (i.get("title") or ""):
                return i
    return None


def _ensure_label(lab: str, made: set) -> None:
    if lab not in made:
        made.add(lab)
        try:
            gh("label", "create", lab)
        except GhError:
            pass  # exists


def file_incidents(incs, dry_run: bool) -> list[str]:
    issues = json.loads(gh("issue", "list", "--state", "open", "--limit", "200",
                           "--json", "number,title,body,labels") or "[]")
    lines, made = [], set()
    pre = "would " if dry_run else ""
    for inc in incs:
        try:
            m = match_issue(inc, issues)
            if m:
                if f"devloop:fp={inc.fp}" in (m.get("body") or ""):
                    continue
                lines.append(f"{pre}{'link' if dry_run else 'linked'} #{m['number']} [{inc.fp}]")
                if not dry_run:
                    n = str(m["number"])
                    _ensure_label("type:ops", made)
                    body = (m.get("body") or "") + f"\n\n<!-- devloop:fp={inc.fp} -->"
                    gh("issue", "edit", n, "--body", body, "--add-label", "type:ops")
                    m["body"] = body  # a second incident linking the same issue keeps this marker
                    gh("issue", "comment", n, "--body", f"devloop: linked to fingerprint {inc.fp}")
                continue
            lines.append(f"{pre}{'create' if dry_run else 'created'} [{inc.fp}] {inc.title}")
            if not dry_run:
                for lab in inc.labels:
                    _ensure_label(lab, made)
                gh("issue", "create", "--title", inc.title, "--body", inc.body, "--label", ",".join(inc.labels))
                if {"prio:P0", "needs:user"} & set(inc.labels):  # filed once, so alerted once
                    notify(f"🚨 {inc.title}", alert=True)
        except GhError as e:
            lines.append(f"error [{inc.fp}]: {_first(e)}")
    live = {i.fp for i in incs}
    if "conn:container" in live:  # prod unseen: every fingerprint looks cleared, none is
        return lines
    for i in issues:
        names = {l["name"] for l in i.get("labels", [])}
        fp = MARKER.search(i.get("body") or "")
        if {"type:ops", "devloop:deployed"} <= names and fp and fp.group(1) not in live:
            try:
                if not dry_run:
                    gh("issue", "comment", str(i["number"]), "--body", "devloop: fingerprint cleared, closing.")
                    gh("issue", "close", str(i["number"]))
                lines.append(f"{'would close' if dry_run else 'closed'} #{i['number']} (fingerprint cleared)")
            except GhError as e:
                lines.append(f"error closing #{i['number']}: {_first(e)}")
    return lines


# ---- commands ----

def detect_and_file(dry_run: bool) -> list:
    ssh = cfg("RAINER_SSH", "prod-container")
    s = load_state()
    snap = detect.snapshot(ssh)
    conn = detect.probe(cfg("DEVLOOP_RAINER_HOST") or None)
    incs, short = detect.incidents_from(snap, conn, _now(), s["gateway_short"])
    for i in incs:
        print(f"{i.fp}  {i.title}")
    if not dry_run:
        s["gateway_short"], s["last_detect"] = short, _now().isoformat()
        save_state(s)
    try:
        for line in file_incidents(incs, dry_run):
            print(line)
    except GhError as e:
        if not dry_run:
            raise
        print(f"gh unavailable: {_first(e)}")
    return incs


def self_update() -> None:
    """Move the runtime clone to origin/main, but only to code that compiles and runs `status`:
    a broken main would otherwise kill both agents, and nothing could merge the fix."""
    repo = Path(__file__).resolve().parents[1]
    if repo != (HOME / "app").resolve():  # never touch a developer's worktree
        return
    g = ["git", "-C", str(repo)]
    prev = run(g + ["rev-parse", "HEAD"], timeout=30).stdout.strip()
    run(g + ["fetch", "-q", "origin"], timeout=60)
    if run(g + ["checkout", "-q", "--detach", "origin/main"], timeout=60).returncode:
        return
    py = sorted(str(f) for f in (repo / "devloop").glob("*.py"))
    p = run([sys.executable, "-m", "py_compile", *py], timeout=60)
    if p.returncode == 0:
        p = run([sys.executable, str(repo / "devloop" / "devloop.py"), "status"], cwd=str(repo), timeout=60)
    if p.returncode and prev:
        run(g + ["checkout", "-q", "--detach", prev], timeout=60)
        notify(f"⛔ devloop: origin/main does not start ({_first(p.stderr or p.stdout) or p.returncode}); "
               f"staying on {prev[:10]}", alert=True)


def _lock():
    """The tick's lock, or None when another holder has it. Keep the handle open while working."""
    HOME.mkdir(parents=True, exist_ok=True)
    f = open(HOME / "lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def tick() -> int:
    lock = _lock()  # noqa: F841 (held until exit)
    if lock is None:
        return 0
    if (HOME / "STOP").exists():
        heartbeat("stopped")
        return 0
    heartbeat("running")
    extra = {}
    try:
        extra["incidents"] = len(detect_and_file(False))
    except Exception as e:
        extra["detect_error"] = _first(e) or type(e).__name__
    halted = (HOME / "HALTED").exists()
    if not halted and budget_ok(_now()):
        try:
            import work
            extra["work"] = work.work_one()  # work_one owns note_success/note_failure
        except Exception as e:
            extra["work_error"] = _first(e) or type(e).__name__
            note_failure(f"work crashed: {e}")
        s = load_state()
        s["last_work"] = _now().isoformat()
        save_state(s)
    bad = "detect_error" in extra or "work_error" in extra or extra.get("work") == "gh-unavailable"
    heartbeat("halted" if (HOME / "HALTED").exists() else "degraded" if bad else "ok", **extra)
    self_update()
    return 0


def digest(dry_run: bool) -> int:
    now = _now()
    try:
        hb = json.loads((HOME / "heartbeat.json").read_text())
        age = now - datetime.fromisoformat(hb["ts"])
    except (OSError, ValueError, KeyError):
        hb, age = {}, None
    stalled = age is None or age > timedelta(minutes=_int("DEVLOOP_STALL_MINUTES", 45))
    halted = (HOME / "HALTED")
    if stalled:
        head = f"⚠️ DEVLOOP STALLED — last heartbeat {'never' if age is None else str(age).split('.')[0] + ' ago'}"
    elif halted.exists():
        head = f"⛔ DEVLOOP HALTED: {halted.read_text().strip()}"
    elif (HOME / "STOP").exists():
        head = "⏸ DEVLOOP STOPPED"
    else:
        head = "✅ devloop alive"
    runs = _runs(now - timedelta(days=1))
    outcomes = {}
    for r in runs:
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
    s = load_state()
    out = [head, f"runs 24h: {len(runs)} {outcomes or ''}".strip(),
           f"consecutive failures: {s['consecutive_failures']}"]
    esc = [r for r in runs if r.get("escalated")]
    out.append(f"escalations 24h: {len(esc)}" + "".join(
        f"\n- #{r['issue']} → {r.get('provider')}:{r.get('model', '')} ({r.get('reason') or '?'})" for r in esc[:5]))
    orr = [r for r in runs if r.get("provider") == "openrouter"]
    if orr:
        out.append(f"openrouter 24h: {len(orr)} calls, ${sum(r.get('usd') or 0 for r in orr):.2f}")
    if hb.get("detect_error"):
        out.append(f"detect error: {hb['detect_error']}")
    if s.get("token_blocked"):
        if not placeholder(cfg("CLAUDE_CODE_OAUTH_TOKEN")):
            if not dry_run:  # the token is in: the next tick works them, so forget the list
                s["token_blocked"] = []
                save_state(s)
        else:
            out.append("blocked on the Claude token: " + ", ".join(f"#{n}" for n in s["token_blocked"]))
    try:
        ops = json.loads(gh("issue", "list", "--state", "open", "--label", "type:ops", "--json", "number,title") or "[]")
        out.append(f"open ops issues: {len(ops)}")
        out += [f"- #{i['number']} {i['title']}" for i in ops]
    except GhError as e:
        out.append(f"gh unavailable: {_first(e)}")
    text = "\n".join(out)
    if dry_run:
        print(text)
    else:
        notify(text, alert=head[0] != "✅")
    return 0


def status() -> int:
    for n in ("heartbeat.json", "state.json", "HALTED", "STOP"):
        p = HOME / n
        print(f"{n}: {p.read_text().strip() if p.exists() else '-'}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devloop")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    sub.add_parser("status")
    for n in ("detect", "work", "digest"):
        p = sub.add_parser(n)
        p.add_argument("--dry-run", action="store_true")
        if n == "work":
            p.add_argument("--issue", type=int)
    a = ap.parse_args(argv)
    if a.cmd == "tick":
        return tick()
    if a.cmd == "status":
        return status()
    if a.cmd == "digest":
        return digest(a.dry_run)
    if a.cmd == "detect":
        detect_and_file(a.dry_run)
        return 0
    import work
    if a.dry_run:
        print(work.work_one(dry_run=True, issue=a.issue))
        return 0
    lock = _lock()  # noqa: F841 (held until exit)
    why = ("a tick is running" if lock is None else "STOP is set" if (HOME / "STOP").exists()
           else "HALTED is set" if (HOME / "HALTED").exists() else None if budget_ok(_now()) else "the budget is spent")
    if why:
        print(f"not working: {why}")
        return 1
    print(work.work_one(issue=a.issue))
    return 0


if __name__ == "__main__":
    sys.exit(main())
