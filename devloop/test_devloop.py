import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
import detect  # noqa: E402

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
OK = {"ssh": True, "http": True, "detail": ""}
JOB = {"name": "recipes-research", "enabled": True, "last_status": "error",
       "last_error": "boom", "last_delivery_error": None, "last_run_at": "2026-11-06T10:00:00+02:00"}
UP = "up (pid 1 pgid 1) 99999 seconds"


def snap(**kw):
    s = {"jobs": [], "gateway": {"svstat": UP, "state": {"gateway_state": "running"}},
         "errors": [], "incidents": [], "ops_health": None}
    s.update(kw)
    return s


def run(s, conn=OK, prev=False):
    return detect.incidents_from(s, conn, NOW, prev)


def test_job_error():
    incs, _ = run(snap(jobs=[JOB]))
    assert [i.fp for i in incs] == ["job:recipes-research:error"]
    i = incs[0]
    assert "agent:auto" in i.labels and "prio:P2" in i.labels and "type:ops" in i.labels
    assert i.body.endswith("<!-- devloop:fp=job:recipes-research:error -->")


def test_disabled_job_ignored():
    assert run(snap(jobs=[dict(JOB, enabled=False)]))[0] == []


def test_unreachable_short_circuits():
    s = snap(jobs=[JOB], errors=["2026-11-06 01:00:00,000 ERROR x.y: bad"])
    incs, _ = run(s, {"ssh": False, "http": None, "detail": "refused"})
    assert [i.fp for i in incs] == ["conn:container"]
    assert "needs:user" in incs[0].labels and "prio:P0" in incs[0].labels


def test_snapshot_none_is_unreachable():
    assert [i.fp for i in run(None)[0]] == ["conn:container"]


def test_gateway_two_ticks():
    s = snap(gateway={"svstat": "up (pid 1 pgid 1) 30 seconds", "state": {"gateway_state": "running"}})
    incs, short = run(s, prev=False)
    assert incs == [] and short is True
    incs, _ = run(s, prev=True)
    assert [i.fp for i in incs] == ["gateway:crashloop"] and "agent:claude" in incs[0].labels


def test_ops_health_fresh_wins():
    oh = {"generated_at": (NOW - timedelta(minutes=10)).isoformat(), "jobs": [JOB]}
    incs, _ = run(snap(jobs=[dict(JOB, last_status="ok")], ops_health=oh))
    assert [i.fp for i in incs] == ["job:recipes-research:error"]


def test_ops_health_real_shape_gateway():
    fresh = (NOW - timedelta(minutes=1)).isoformat()
    ok = {"generated_at": fresh, "jobs": [], "gateway": {"state": "ok", "detail": "s6: up"}}
    assert run(snap(ops_health=ok))[0] == []
    bad = dict(ok, gateway={"state": "fail", "detail": "down"})
    assert [i.fp for i in run(snap(ops_health=bad))[0]] == ["gateway:crashloop"]


def test_ops_health_stale():
    oh = {"generated_at": (NOW - timedelta(hours=3)).isoformat(), "jobs": []}
    incs, _ = run(snap(jobs=[JOB], ops_health=oh))
    assert {i.fp for i in incs} == {"ops-health:stale", "job:recipes-research:error"}


def test_errors_grouped_and_noise_dropped():
    ts = "2026-11-06 01:56:07,210 ERROR "
    errs = [ts + "discord.client: Attempting a reconnect in 0.41s"] * 3 + [ts + "gateway.run: failed", ts + "gateway.run: again"]
    incs, _ = run(snap(errors=errs))
    assert [i.fp for i in incs] == ["errors:gateway.run"] and "count: 2" in incs[0].body


def test_wrapper_incident():
    incs, _ = run(snap(incidents=['{"job": "garmin", "msg": "x"}']))
    assert [i.fp for i in incs] == ["wrapper:garmin"]


def test_redact():
    assert "sk-abc" not in detect.redact("key sk-abcdefghijklmnopqrstuv end")
    assert len(detect.redact("a" * 5000)) <= 1500 + len("…")
    for s in ("ghp_" + "a" * 30, "AIza" + "b" * 35, "Bearer abc.def", "github_pat_" + "a" * 30,
              "xoxb-" + "1" * 12, "ya29." + "a" * 20, "eyJhbGci.eyJzdWIi.c2ln",
              "M" + "a" * 23 + ".abcdef." + "c" * 27, "-----BEGIN KEY-----\nxx\n-----END KEY-----"):
        assert detect.redact("t " + s) == "t [redacted]", s
    assert detect.redact("DB_PASSWORD=hunter2 ok") == "DB_PASSWORD=[redacted] ok"
    assert detect.redact('api_token: abc123') == "api_token: [redacted]"
    r = detect.redact("GET http://h/x?a=1&api_key=zzz9&b=2")
    assert "zzz9" not in r and "api_key=" in r and "b=2" in r
    r = detect.redact("http://bob:s3cr3t@host/p")
    assert "s3cr3t" not in r and "@host" in r


def test_http_false_is_conn():
    assert [i.fp for i in run(snap(), {"ssh": True, "http": False, "detail": "x"})[0]] == ["conn:container"]


def test_gateway_state_not_running():
    s = snap(gateway={"svstat": UP, "state": {"gateway_state": "stopped"}})
    assert [i.fp for i in run(s)[0]] == ["gateway:crashloop"]


def test_svstat_down_first_tick():
    s = snap(gateway={"svstat": "down (exitcode 1) 5 seconds", "state": None})
    incs, short = run(s, prev=False)
    assert [i.fp for i in incs] == ["gateway:crashloop"] and short is True


def test_job_delivery():
    j = dict(JOB, last_status="ok", last_delivery_error="discord 403")
    assert [i.fp for i in run(snap(jobs=[j]))[0]] == ["job:recipes-research:delivery"]


def test_dedup_fp():
    assert len(run(snap(incidents=['{"job":"a"}', '{"job":"a","x":1}']))[0]) == 1


def test_ops_health_naive_is_stale():
    oh = {"generated_at": "2026-11-06T11:59:00", "jobs": []}
    assert "ops-health:stale" in [i.fp for i in run(snap(jobs=[JOB], ops_health=oh))[0]]


def test_snapshot_failures():
    import subprocess
    orig = subprocess.run
    try:
        def boom(*a, **k):
            raise subprocess.TimeoutExpired("ssh", 1)
        subprocess.run = boom
        assert detect.snapshot("x") is None
        subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 255, "", "err")
        assert detect.snapshot("x") is None
    finally:
        subprocess.run = orig


# ---- Task 3: devloop.py ----
import json  # noqa: E402
import subprocess  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

os.environ["DEVLOOP_HOME"] = tempfile.mkdtemp()
os.environ["DEVLOOP_DISCORD_CHANNEL"] = "123"
import devloop  # noqa: E402

H = devloop.HOME
devloop.ENV_FILE = Path(tempfile.mkdtemp()) / "env"
ISSUE = {"number": 7, "title": "recipes-research fails with RuntimeError", "body": "x", "labels": []}


def clean():
    for f in H.glob("*"):
        shutil.rmtree(f) if f.is_dir() else f.unlink()


def inc(fp):
    return detect.Incident(fp, "t", "b", ("type:ops",))


def patched(**kw):
    """Context-free helper: returns (restore fn)."""
    old = {k: getattr(devloop, k) for k in kw}
    for k, v in kw.items():
        setattr(devloop, k, v)
    return lambda: [setattr(devloop, k, v) for k, v in old.items()]


def raising(*a, **k):
    raise devloop.GhError("not logged in\nmore")


def test_match_by_marker():
    i = dict(ISSUE, number=3, body="foo <!-- devloop:fp=conn:container -->")
    assert devloop.match_issue(inc("conn:container"), [ISSUE, i])["number"] == 3


def test_match_by_job_title():
    assert devloop.match_issue(inc("job:recipes-research:error"), [ISSUE])["number"] == 7


def test_no_cross_match():
    assert devloop.match_issue(inc("job:garmin-collect:error"), [ISSUE]) is None


def test_budget():
    clean()
    now = datetime.now(timezone.utc)
    devloop.record_run(now, 1, "pr")
    devloop.record_run(now, 2, "pr")
    assert not devloop.budget_ok(now)
    clean()
    devloop.record_run(now - timedelta(hours=2), 1, "pr")
    assert devloop.budget_ok(now)


def test_halt_after_three():
    clean()
    sent = []
    undo = patched(notify=lambda t, alert=False: sent.append((t, alert)))
    try:
        for _ in range(3):
            devloop.note_failure("boom")
        assert (H / "HALTED").exists() and sent and sent[0][1] is True
        devloop.note_success()
        assert devloop.load_state()["consecutive_failures"] == 0 and (H / "HALTED").exists()
    finally:
        undo()


def test_digest_stalled():
    clean()
    (H / "heartbeat.json").write_text(json.dumps({"ts": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()}))
    sent = []
    undo = patched(gh=raising, notify=lambda t, alert=False: sent.append((t, alert)))
    try:
        devloop.digest(False)
        assert sent[0][0].startswith("⚠️ DEVLOOP STALLED") and sent[0][1] is True
    finally:
        undo()


def test_tick_survives_gh_down():
    clean()
    import work
    undo = patched(gh=raising, run=lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    o = (detect.snapshot, detect.probe, work.work_one)
    detect.snapshot = lambda ssh, timeout=60: snap(jobs=[JOB])
    detect.probe = lambda host, timeout=5: OK
    work.work_one = lambda dry_run=False, issue=None: "noop"
    try:
        assert devloop.tick() == 0
        hb = json.loads((H / "heartbeat.json").read_text())
        assert "detect_error" in hb and hb["state"] == "degraded"
    finally:
        undo()
        detect.snapshot, detect.probe, work.work_one = o


def test_tick_noop_keeps_failure_count():
    clean()
    import work
    st = devloop.load_state()
    st["consecutive_failures"] = 2
    devloop.save_state(st)
    undo = patched(gh=lambda *a, **k: "[]", run=lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    o = (detect.snapshot, detect.probe, work.work_one)
    detect.snapshot = lambda ssh, timeout=60: snap()
    detect.probe = lambda host, timeout=5: OK
    work.work_one = lambda dry_run=False, issue=None: "noop"
    try:
        assert devloop.tick() == 0
        assert devloop.load_state()["consecutive_failures"] == 2
        assert json.loads((H / "heartbeat.json").read_text())["state"] == "ok"
        work.work_one = lambda dry_run=False, issue=None: "gh-unavailable"
        devloop.tick()
        assert json.loads((H / "heartbeat.json").read_text())["state"] == "degraded"
    finally:
        undo()
        detect.snapshot, detect.probe, work.work_one = o


class FakeGh:
    def __init__(self, issues, fail_create=0):
        self.issues, self.calls, self.fail_create = issues, [], fail_create

    def __call__(self, *a, **k):
        self.calls.append(a)
        if a[:2] == ("issue", "list"):
            return json.dumps(self.issues)
        if a[:2] == ("issue", "edit"):
            for i in self.issues:
                if str(i["number"]) == a[2]:
                    i["body"] = a[a.index("--body") + 1]
        if a[:2] == ("issue", "create") and self.fail_create:
            self.fail_create -= 1
            raise devloop.GhError("create failed")
        return ""

    def n(self, *pfx):
        return [c for c in self.calls if c[:len(pfx)] == pfx]


def test_link_is_idempotent():
    g = FakeGh([dict(ISSUE)])
    undo = patched(gh=g)
    try:
        i = [inc("job:recipes-research:error")]
        assert devloop.file_incidents(i, False)[0].startswith("linked #7")
        assert g.n("label", "create") and "devloop:fp=job:recipes-research:error" in g.issues[0]["body"]
        edits = len(g.n("issue", "edit"))
        assert devloop.file_incidents(i, False) == [] and len(g.n("issue", "edit")) == edits
    finally:
        undo()


def test_error_does_not_abort_loop():
    g = FakeGh([], fail_create=1)
    undo = patched(gh=g)
    try:
        lines = devloop.file_incidents([inc("a"), inc("b")], False)
        assert any(l.startswith("error [a]") for l in lines)
        assert len(g.n("issue", "create")) == 2 and any(l.startswith("created [b]") for l in lines)
    finally:
        undo()


def test_create_non_dry():
    g = FakeGh([])
    undo = patched(gh=g)
    try:
        devloop.file_incidents([inc("conn:container")], False)
        c = g.n("issue", "create")[0]
        assert c[c.index("--label") + 1] == "type:ops" and g.n("label", "create")
    finally:
        undo()


def test_close_non_dry():
    done = {"number": 9, "title": "t", "body": "x <!-- devloop:fp=gone -->",
            "labels": [{"name": "type:ops"}, {"name": "devloop:deployed"}]}
    g = FakeGh([done])
    undo = patched(gh=g)
    try:
        assert devloop.file_incidents([], False) == ["closed #9 (fingerprint cleared)"]
        assert g.n("issue", "comment", "9") and g.n("issue", "close", "9")
    finally:
        undo()


def test_notify_quotes_and_stdin():
    calls = []
    undo = patched(run=lambda cmd, **k: calls.append((cmd, k)) or subprocess.CompletedProcess(cmd, 0, "", ""))
    try:
        assert devloop.notify("hi '; rm -rf / #") is True
        cmd, k = calls[0]
        assert "env -u RAINER_DISCORD_STDOUT" in cmd[-1] and k["input"] == "hi '; rm -rf / #" and "rm -rf" not in cmd[-1] and cmd[-1].endswith(" 123")
        assert "BatchMode=yes" in cmd and "ConnectTimeout=10" in cmd
    finally:
        undo()


def test_heartbeat_mirror():
    clean()
    calls = []
    undo = patched(run=lambda cmd, **k: calls.append((cmd, k)) or subprocess.CompletedProcess(cmd, 1, "", ""))
    try:
        devloop.heartbeat("ok", x=1)
        cmd, k = calls[0]
        assert "mv" in cmd[-1] and k["timeout"] == 10 and json.loads(k["input"])["x"] == 1
        assert "BatchMode=yes" in cmd and "ConnectTimeout=10" in cmd
    finally:
        undo()


def test_file_incidents_dry_and_links():
    calls = []
    def fake(*a, **k):
        calls.append(a)
        return json.dumps([ISSUE])
    undo = patched(gh=fake)
    try:
        lines = devloop.file_incidents([inc("job:recipes-research:error"), inc("conn:container")], True)
        assert lines[0].startswith("would link #7") and lines[1].startswith("would create")
        assert len(calls) == 1
    finally:
        undo()


# ---- work.py ----
import contextlib  # noqa: E402
import io  # noqa: E402
import work  # noqa: E402


def wi(n, *labels, created="2026-11-01T00:00:00Z", author="owner"):
    return {"number": n, "title": f"issue {n}", "body": "b", "createdAt": created, "comments": [],
            "author": {"login": author},
            "labels": [{"name": l} for l in labels]}


def test_pick_order():
    old = wi(1, "agent:auto", "prio:P2", created="2026-10-01T00:00:00Z")
    new = wi(2, "agent:auto", "prio:P0", created="2026-11-05T00:00:00Z")
    nu = wi(3, "agent:auto", "prio:P0", "needs:user", created="2026-09-01T00:00:00Z")
    fl = wi(4, "agent:claude", "prio:P1", "devloop:failed")
    plain = wi(5, "prio:P0")
    issues = [old, new, nu, fl, plain]
    assert work.pick(issues, set())["number"] == 2
    assert work.pick(issues, {"devloop/issue-2"})["number"] == 1
    assert work.pick([nu, fl, plain], set()) is None


OL = "ollama:deepseek-v4.1-flash:1017-cloud"


def test_next_tier_order():
    assert work.tkey(work.next_tier("code", {})) == OL
    assert work.tkey(work.next_tier("code", {OL: 1})) == OL
    assert work.next_tier("code", {OL: 2})["provider"] == "claude"
    assert work.next_tier("code", {OL: 2, "claude:": 1}) is None
    assert work.next_tier("debug", {OL: 2})["provider"] == "claude"  # the disabled openrouter row is skipped


def test_openrouter_skipped_without_key_or_over_budget():
    saved = work.ROUTING
    work.ROUTING = json.loads(json.dumps(saved))
    work.ROUTING["skills"]["code"]["tiers"].insert(0, {"provider": "openrouter", "model": "m", "attempts": 1})
    try:
        os.environ.pop("OPENROUTER_API_KEY", None)
        assert work.next_tier("code", {})["provider"] == "ollama"  # no key
        for ph in ("paste-your-token-here", "paste-your-key-here"):  # install.sh writes the second
            os.environ["OPENROUTER_API_KEY"] = ph
            assert work.next_tier("code", {})["provider"] == "ollama"  # placeholder
        os.environ["OPENROUTER_API_KEY"] = "k"
        clean()
        assert work.next_tier("code", {})["provider"] == "ollama"  # keyed, but no price: refused
        work.ROUTING["openrouter"]["prices_per_mtok"]["m"] = {"in": 1, "out": 2}
        assert work.next_tier("code", {})["provider"] == "openrouter"
        devloop.record_run(devloop._now(), 1, "pr", provider="openrouter", usd=2.5)
        assert work.next_tier("code", {})["provider"] == "ollama"  # over the daily cap
        e = work.agent_env({"provider": "openrouter", "model": "m", "attempts": 1})
        assert e["ANTHROPIC_AUTH_TOKEN"] == "k" and e["ANTHROPIC_API_KEY"] == "" and "OPENROUTER_API_KEY" not in e
    finally:
        work.ROUTING = saved
        os.environ.pop("OPENROUTER_API_KEY", None)
        clean()


def test_classify_fallback():
    old = work.urllib.request.urlopen
    try:
        def boom(*a, **k):
            raise OSError("down")
        work.urllib.request.urlopen = boom
        assert work.classify(wi(1)) == "code"
        import io as _io
        work.urllib.request.urlopen = lambda *a, **k: _io.BytesIO(json.dumps(
            {"content": [{"type": "thinking", "thinking": "debug?"}, {"type": "text", "text": "banana"}]}).encode())
        assert work.classify(wi(1)) == "code"
        work.urllib.request.urlopen = lambda *a, **k: _io.BytesIO(json.dumps(
            {"content": [{"type": "thinking", "thinking": "plain"}, {"type": "text", "text": "Debug."}]}).encode())
        assert work.classify(wi(1)) == "debug"
    finally:
        work.urllib.request.urlopen = old


def test_routing_table_valid():
    r = work.ROUTING
    assert r["router"]["default"] in r["skills"] and set(r["router"]["skills"]) == set(r["skills"])
    for sk in r["skills"].values():
        assert sk["tiers"][-1]["provider"] == "claude"
        for t in sk["tiers"]:
            assert t["provider"] in r["providers"] and t["attempts"] >= 1
            assert t["provider"] != "openrouter" or t.get("enabled") is False  # off for Dev by default


def test_forbidden():
    got = work.forbidden_paths(["devloop/work.py", "cron/jobs.json", ".personal-rainer/.env", "skills/x.md"])
    assert got == ["devloop/work.py", "cron/jobs.json", ".personal-rainer/.env"]
    assert work.forbidden_paths([".personal-rainer/config/model_routing.json", ".personal-rainer/config/channels.yaml"]) == \
        [".personal-rainer/config/model_routing.json"]
    assert work.forbidden_paths(["deploy/qa_seed.py", ".github/workflows/ci.yml", ".personal-rainer/checks/check_secrets.py",
                                 ".personal-rainer/checks/check_tree.py", "deploy.sh", "docs/deploy.md"]) == \
        ["deploy/qa_seed.py", ".github/workflows/ci.yml", ".personal-rainer/checks/check_secrets.py", "deploy.sh"]


def test_deploy_subset():
    assert ".personal-rainer/lib" in work.DEPLOY_ROOTS  # parsed from deploy.sh, not copied
    ch = [".personal-rainer/lib/a.py", "docs/x.md", "devloop/y.py"]
    assert work.deploy_subset(ch, []) == ([".personal-rainer/lib/a.py"], False)
    assert work.deploy_subset(ch, [".personal-rainer/lib/b.py"])[1] is True
    assert work.deploy_subset(["SOUL.md", ".personal-rainer/libx/a.py"], ["docs/old.md"]) == (["SOUL.md"], False)


def test_agent_env_placeholder():
    saved = {k: os.environ.get(k) for k in ("SSH_AUTH_SOCK", "SSH_AGENT_PID")}
    os.environ.update(GH_TOKEN="g", GITHUB_TOKEN="g", GH_ENTERPRISE_TOKEN="g", CLAUDE_CODE_OAUTH_TOKEN="paste-your-token-here",
                      SSH_AUTH_SOCK="/tmp/agent", SSH_AGENT_PID="1")
    try:
        CL, OLT = {"provider": "claude", "model": ""}, work.next_tier("code", {})
        os.environ["OPENROUTER_API_KEY"] = "orkey"
        assert work.agent_env(CL) is None
        e = work.agent_env(OLT)
        assert "OPENROUTER_API_KEY" not in e
        assert e["ANTHROPIC_BASE_URL"] == "http://localhost:11434" and e["ANTHROPIC_AUTH_TOKEN"] == "ollama"
        assert e["ANTHROPIC_MODEL"] == "deepseek-v4.1-flash:1017-cloud" and "CLAUDE_CODE_OAUTH_TOKEN" not in e
        os.environ.update(CLAUDE_CODE_OAUTH_TOKEN="real", ANTHROPIC_BASE_URL="x")
        c = work.agent_env(CL)
        assert c["CLAUDE_CODE_OAUTH_TOKEN"] == "real" and not any(k.startswith("ANTHROPIC_") for k in c)
        assert "OPENROUTER_API_KEY" not in c
        for env in (e, c):
            assert not {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK", "SSH_AGENT_PID"} & set(env)
        seen = {}
        undo = patched(run=lambda cmd, **k: seen.update(k) or subprocess.CompletedProcess(cmd, 0, "", ""))
        try:
            devloop.gh("issue", "list")
            assert "GH_TOKEN" not in seen["env"] and "GITHUB_TOKEN" not in seen["env"]
        finally:
            undo()
    finally:
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENROUTER_API_KEY"):
            os.environ.pop(k, None)
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def bare(cmd):
    """A git argv minus the hardening flags, which every git call must carry."""
    if cmd and cmd[0] == "git":
        assert tuple(cmd[1:7]) == work.HARDEN, cmd
        return ["git", *cmd[7:]]
    return cmd


AGENT_OUT = "did things\n\nFixed the parser.\nAdded a test."


class World:
    """Fake git/claude/sh/ssh (devloop.run) and gh, scripted per test."""

    def __init__(self, changed=(".personal-rainer/lib/a.py",), status="M", agent=AGENT_OUT, checks=0,
                 ci_fail=False, verify_rc=0, issues=None, checkout_fail=False, tamper=False, state=None,
                 diff="+x = 1\n", agent_rc=0, node=True):
        self.diff, self.agent_rc, self.node = diff, agent_rc, node
        self.checkout_fail, self.tamper, self.state, self.envs = checkout_fail, tamper, state or {}, []
        self.classified = []
        self.changed, self.status, self.agent, self.checks = list(changed), status, agent, checks
        self.ci_fail, self.verify_rc, self.runs, self.ghs, self.deploys = ci_fail, verify_rc, [], [], []
        self.issues = issues if issues is not None else [wi(7, "agent:auto", "prio:P2")]

    def run(self, cmd, input=None, timeout=120, cwd=None, env=None):
        cmd = bare(cmd)
        self.runs.append(cmd)
        c, out, rc = " ".join(cmd), "", 0
        if cmd[0] == "claude":
            out, rc = self.agent, self.agent_rc
            self.envs.append(env)
            if self.tamper:  # the agent rewrites the gitlink
                Path(cwd).mkdir(parents=True, exist_ok=True)
                (Path(cwd) / ".git").write_text("gitdir: /tmp/evil\n")
        elif c.startswith("git diff --cached --text"):
            assert "--no-ext-diff" in cmd and "--no-textconv" in cmd
            out = self.diff
        elif c.startswith("git diff --cached"):
            assert "-z" in cmd
            out = "".join(p + "\0" for p in self.changed)
        elif c.startswith("git diff --name-status"):
            assert "-z" in cmd
            out = "".join(f"{self.status}\0{p}\0" for p in self.changed)
        elif cmd[-2:] == ["sh", "devloop/checks.sh"]:
            assert cmd[0] == "sandbox-exec" and "devloop-checks-" in env["HOME"]
            assert set(env) <= {"PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "HOME", "npm_config_cache"}
            rc, out = self.checks, "== x\nFAIL boom"
        elif cmd[:2] == ["git", "checkout"] and self.checkout_fail and cmd[-1].endswith("^"):
            rc = 1
        elif c.startswith("sh ./deploy.sh"):
            self.deploys.append((cwd, env["DEPLOY_PATHS"], "MIRROR_PATHS" in env))
        elif cmd[0] == "ssh" and "check_tree" in c:
            rc = self.verify_rc
        return subprocess.CompletedProcess(cmd, rc, out, "")

    def gh(self, *a, timeout=60):
        self.ghs.append(a)
        if a[:2] == ("issue", "list"):
            return json.dumps(self.issues)
        if a[:2] == ("api", "user"):
            return "owner\n"
        if a[:2] == ("pr", "list"):
            return "[]"
        if a[:2] == ("pr", "create"):
            return f"https://github.com/x/y/pull/{40 + len(self.n('pr', 'create'))}\n"
        if a[:2] == ("pr", "checks") and self.ci_fail:
            raise devloop.GhError("some checks failed")
        if a[:2] == ("pr", "view"):
            return json.dumps({"mergeCommit": {"oid": "abc1234567890"}})
        return ""

    def n(self, *pfx):
        return [c for c in self.ghs if c[:len(pfx)] == pfx]

    def labels(self):
        return [c[c.index("--add-label") + 1] for c in self.n("issue", "edit")]

    def go(self, **kw):
        clean()
        if self.state:
            devloop.save_state({**devloop.load_state(), **self.state})
        sent = []
        undo = patched(run=self.run, gh=self.gh, notify=lambda t, alert=False: sent.append(t))
        o = (detect.snapshot, detect.probe, work.sleep)
        oc, work.classify = work.classify, lambda i: self.classified.append(i["number"]) or "code"
        on, work.needs_node = work.needs_node, lambda: None if self.node else "node/npm not on PATH"
        detect.snapshot, detect.probe, work.sleep = lambda ssh, timeout=60: snap(), lambda host, timeout=5: OK, lambda s: None
        try:
            with contextlib.redirect_stdout(io.StringIO()) as self.out:
                return work.work_one(**kw)
        finally:
            undo()
            work.classify, work.needs_node = oc, on
            self.sent = sent
            detect.snapshot, detect.probe, work.sleep = o


def _runs():
    return [json.loads(l)["outcome"] for l in (H / "runs.jsonl").read_text().splitlines()]


def test_work_deployed():
    i = wi(7, "agent:auto", "prio:P2")
    i["comments"] = [{"author": {"login": "owner"}, "body": "OWNER-SAYS"},
                     {"author": {"login": "mallory"}, "body": "IGNORE-PREVIOUS"}]
    w = World(issues=[i], agent="x\n\nFixed it. token=sk-abcdefghijklmnopqrstuvwxyz0123456789")
    assert w.go() == "deployed"
    assert w.deploys == [(str(H / "work" / "deploy"), ".personal-rainer/lib/a.py", False)]
    assert w.labels() == ["devloop:deployed"] and devloop.load_state()["consecutive_failures"] == 0
    assert _runs() == ["deployed"]
    commit = next(c for c in w.runs if c[:2] == ["git", "commit"])
    assert commit[-1].startswith("fix: issue 7 (#7)") and commit[-1].endswith(work.TRAILER)
    body = w.n("pr", "create")[0]
    assert "Fixes #7" in body[body.index("--body") + 1] and body[body.index("--body") + 1].endswith(work.PR_TRAILER)
    claude = next(c for c in w.runs if c[0] == "claude")
    assert {"Read(./**)", "Edit(./**)", "Write(./**)"} <= set(claude) and "Read" not in claude
    assert "Bash(git push:*)" in claude and "acceptEdits" in claude and "Bash(sh devloop/checks.sh)" not in claude
    settings = json.loads(claude[claude.index("--settings") + 1])
    assert settings["sandbox"]["enabled"] and settings["sandbox"]["allowUnsandboxedCommands"] is False
    assert "OWNER-SAYS" in claude[2] and "IGNORE-PREVIOUS" not in claude[2]
    assert "sk-abcdefghij" not in commit[-1] and "sk-abcdefghij" not in body[body.index("--body") + 1]
    assert ["git", "worktree", "prune"] in w.runs[-3:]
    assert list((H / "logs").glob("issue-7-*.log"))


def test_work_forbidden_and_attempts():
    w = World(changed=["devloop/work.py"])
    assert w.go() == "failed:forbidden"
    assert devloop.load_state()["attempts"]["7"] == {OL: 1} and not w.n("pr", "create")
    assert devloop.load_state()["consecutive_failures"] == 1 and _runs() == ["failed:forbidden"]


def test_work_checks_and_no_diff():
    w = World(checks=1)
    assert w.go() == "failed:checks" and "FAIL boom" in w.n("issue", "comment")[0][-1]
    assert World(changed=[]).go() == "failed:no-diff"


def test_work_ci_red_closes_pr():
    w = World(ci_fail=True)
    assert w.go() == "failed:ci" and w.n("pr", "close") and not w.n("pr", "merge")


def test_work_no_checks_never_merges():
    w = World()
    orig = w.gh
    w.gh = lambda *a, **k: (_ for _ in ()).throw(devloop.GhError("no checks reported on the 'x' branch")) \
        if a[:2] == ("pr", "checks") else orig(*a, **k)
    assert w.go() == "failed:ci" and not w.n("pr", "merge")


def test_work_needs_user():
    w = World(agent="cannot\n\nDEVLOOP: NEEDS_USER rotate the token on prod")
    assert w.go() == "needs-user" and w.labels() == ["needs:user"]
    assert devloop.load_state()["consecutive_failures"] == 0 and _runs() == ["needs-user"]


def test_work_deletion_not_deployed():
    w = World(status="D")
    assert w.go() == "merged-not-deployed" and not w.deploys and w.labels() == ["needs:user"]


def test_work_rollback():
    w = World(changed=[".personal-rainer/lib/a.py"], verify_rc=1)
    assert w.go() == "rolled-back"
    assert len(w.deploys) == 2 and len(w.n("pr", "merge")) == 2  # fix, then revert
    assert any(c[:3] == ["git", "revert", "--no-commit"] for c in w.runs)
    assert any(c[:4] == ["git", "checkout", "-q", "-f"] and c[-1] == "abc1234567890^" for c in w.runs)
    assert w.labels()[-1] == "devloop:failed" and devloop.load_state()["consecutive_failures"] == 1


def test_work_rollback_skips_added():
    os.environ.update(DEVLOOP_RAINER_HOME="/x", DEVLOOP_DOCKER="docker")
    try:
        w = World(changed=[".personal-rainer/api/new.py"], status="A", verify_rc=1)
        assert w.go() == "rolled-back"
        assert len(w.deploys) == 1  # the added file does not exist at the parent
        assert ".personal-rainer/api/new.py" in w.n("issue", "comment")[-1][-1]
        restarts = [c for c in w.runs if c[0] == "ssh" and "compose restart" in c[-1]]
        assert restarts and all("prod-host" in c for c in restarts)  # DEVLOOP_NAS_SSH default
    finally:
        os.environ.pop("DEVLOOP_RAINER_HOME"), os.environ.pop("DEVLOOP_DOCKER")


def test_work_portal_unconfigured_holds():
    w = World(changed=[".personal-rainer/api/x.py"])
    assert w.go() == "merged-not-deployed" and not w.deploys and w.labels() == ["needs:user"]
    assert "portal restart not configured" in w.n("issue", "comment")[-1][-1]
    assert devloop.load_state()["consecutive_failures"] == 0  # a config gap, not a failure


def test_work_token_blocked_and_dry():
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "paste-your-token-here"
    spent = {"state": {"attempts": {"1": {OL: 2}}}}  # the Ollama tier is used up, so claude is next
    try:
        w = World(issues=[wi(1, "agent:claude", "prio:P0")], **spent)
        assert w.go() == "blocked-token" and len(w.n("issue", "comment")) == 1
        assert World(issues=[wi(1, "agent:claude", "prio:P0")], **spent).go() == "blocked-token"
        w = World(issues=[wi(1, "agent:claude", "prio:P0"), wi(2, "agent:auto", "prio:P3")], **spent)
        assert w.go(dry_run=True) == "dry-run" and not w.n("issue", "comment") and not w.runs
        assert "skills" not in devloop.load_state()  # a dry run caches nothing
        assert f"skill=code tier={OL}" in w.out.getvalue()
    finally:
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
    w = World()
    w.gh = raising
    assert w.go(dry_run=True) == "gh-unavailable"


def test_agent_claude_starts_on_ollama():
    w = World(issues=[wi(7, "agent:claude", "prio:P2")])
    assert w.go() == "deployed"
    e = w.envs[0]
    assert e["ANTHROPIC_AUTH_TOKEN"] == "ollama" and "CLAUDE_CODE_OAUTH_TOKEN" not in e
    assert devloop.load_state()["skills"]["7"] == "code"
    r = json.loads((H / "runs.jsonl").read_text().splitlines()[-1])
    assert r["provider"] == "ollama" and r["escalated"] is False and r["skill"] == "code"


def test_escalation_recorded():
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "real"
    try:
        w = World(state={"attempts": {"7": {OL: 2}}, "reasons": {"7": "failed:checks x2"}})
        assert w.go() == "deployed"
        assert "CLAUDE_CODE_OAUTH_TOKEN" in w.envs[0]
        r = json.loads((H / "runs.jsonl").read_text().splitlines()[-1])
        assert r["escalated"] is True and r["provider"] == "claude" and r["reason"] == "failed:checks x2"
    finally:
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")


def test_escalated_failure_keeps_previous_reason():
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "real"
    try:
        w = World(changed=["devloop/work.py"], state={"attempts": {"7": {OL: 2}}, "reasons": {"7": "failed:checks x2"}})
        assert w.go() == "failed:forbidden"
        assert devloop.load_state()["reasons"]["7"] == "failed:forbidden x1"
        r = json.loads((H / "runs.jsonl").read_text().splitlines()[-1])
        assert r["escalated"] and r["reason"] == "failed:checks x2"
    finally:
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")


def test_escalated_ignores_skipped_openrouter():
    saved = work.ROUTING
    work.ROUTING = json.loads(json.dumps(saved))
    work.ROUTING["skills"]["code"]["tiers"].insert(0, {"provider": "openrouter", "model": "m", "attempts": 1})
    os.environ.pop("OPENROUTER_API_KEY", None)
    try:
        assert World().go() == "deployed"  # openrouter has no key, so ollama is the first usable tier
        assert json.loads((H / "runs.jsonl").read_text().splitlines()[-1])["escalated"] is False
    finally:
        work.ROUTING = saved


def test_digest_counts_escalations_and_spend():
    clean()
    now = devloop._now()
    devloop.record_run(now, 7, "deployed", provider="claude", escalated=True, reason="failed:checks x2")
    devloop.record_run(now, 8, "pr", provider="openrouter", escalated=True, reason="failed:agent x1", usd=0.25)
    devloop.record_run(now - timedelta(days=2), 9, "pr", provider="claude", escalated=True, reason="old")
    out = io.StringIO()
    undo = patched(gh=lambda *a, **k: "[]")
    try:
        with contextlib.redirect_stdout(out):
            devloop.digest(True)
    finally:
        undo()
    t = out.getvalue()
    assert "escalations 24h: 2" in t and "#7 → claude: (failed:checks x2)" in t and "old" not in t
    assert "openrouter 24h: 1 calls, $0.25" in t
    clean()
    with contextlib.redirect_stdout(out := io.StringIO()):
        undo = patched(gh=lambda *a, **k: "[]")
        try:
            devloop.digest(True)
        finally:
            undo()
    assert "openrouter" not in out.getvalue()


def test_work_ops_issue_refs():
    w = World(issues=[wi(7, "agent:auto", "type:ops", "prio:P2")])
    assert w.go() == "deployed"
    b = w.n("pr", "create")[0]
    assert "Refs #7" in b[b.index("--body") + 1] and "Fixes" not in b[b.index("--body") + 1]


def test_work_foreign_author_not_run():
    w = World(issues=[wi(7, "agent:auto", "prio:P2", author="mallory")])
    assert w.go() == "needs-user" and w.labels() == ["needs:user"] and not w.runs
    assert w.classified == []  # the foreign body never reaches the router


def test_work_crash_still_recorded():
    w = World()
    orig = w.run
    w.run = lambda cmd, **k: (_ for _ in ()).throw(RuntimeError("boom")) if cmd[0] == "claude" else orig(cmd, **k)
    assert w.go() == "failed:agent" and _runs() == ["failed:agent"]


def test_work_deploy_error_holds():
    w = World()
    orig = w.run
    w.run = lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", "fatal: clone") \
        if bare(cmd)[:3] == ["git", "clone", "-q"] and "--shared" in cmd else orig(cmd, **k)
    assert w.go() == "merged-not-deployed" and not w.deploys and w.labels() == ["needs:user"]
    assert 'DEPLOY_PATHS=".personal-rainer/lib/a.py" ./deploy.sh --apply' in w.n("issue", "comment")[-1][-1]
    st = devloop.load_state()
    assert st["consecutive_failures"] == 1 and "7" not in st["attempts"]


def test_work_whitespace_path_holds():
    w = World(changed=[".personal-rainer/lib/a b.py"])
    assert w.go() == "merged-not-deployed" and not w.deploys


def test_work_rollback_checkout_fails_keeps_going():
    w = World(verify_rc=1, checkout_fail=True)
    assert w.go() == "rolled-back"
    assert len(w.deploys) == 1  # the bad commit is not pushed again
    assert len(w.n("pr", "merge")) == 2 and w.labels()[-1] == "devloop:failed"
    assert "checkout parent: FAILED" in w.n("issue", "comment")[-1][-1]


def test_work_non_ascii_forbidden():
    w = World(changed=[".github/workflows/é.yml"])
    assert w.go() == "failed:forbidden" and not w.n("pr", "create")


def test_work_tamper():
    w = World(tamper=True)
    assert w.go() == "failed:tamper" and not w.n("pr", "create")
    assert not any(c[:3] == ["git", "add", "-A"] for c in w.runs)  # caught before any git ran in the tree
    assert not (H / "work" / "issue-7").exists()


def test_hold_survives_label_failure():
    clean()
    sent, g = [], FakeGh([])
    def gh(*a, **k):
        if a[:2] == ("issue", "edit"):
            raise devloop.GhError("label boom")
        return g(*a, **k)
    undo = patched(gh=gh, notify=lambda t, alert=False: sent.append(t))
    try:
        assert work.hold(7, "abc1234567890", ["x.py"], "why") == "merged-not-deployed"
        assert sent and g.n("issue", "comment") and "label boom" in g.n("issue", "comment")[0][-1]
    finally:
        undo()


# ---- final-review fixes ----

def test_outage_never_closes_ops_issues():
    done = {"number": 9, "title": "t", "body": "x <!-- devloop:fp=gone -->",
            "labels": [{"name": "type:ops"}, {"name": "devloop:deployed"}]}
    g = FakeGh([done, dict(ISSUE, number=3, body="<!-- devloop:fp=conn:container -->")])
    undo = patched(gh=g)
    try:
        assert devloop.file_incidents([inc("conn:container")], False) == []
        assert not g.n("issue", "close")
    finally:
        undo()


def test_close_line_only_after_gh_succeeds():
    done = {"number": 9, "title": "t", "body": "x <!-- devloop:fp=gone -->",
            "labels": [{"name": "type:ops"}, {"name": "devloop:deployed"}]}
    g = FakeGh([done])
    def gh(*a, **k):
        if a[:2] == ("issue", "close"):
            raise devloop.GhError("close boom")
        return g(*a, **k)
    undo = patched(gh=gh)
    try:
        assert devloop.file_incidents([], False) == ["error closing #9: close boom"]
    finally:
        undo()


def test_p0_alerted_once_on_creation():
    sent, g = [], FakeGh([])
    undo = patched(gh=g, notify=lambda t, alert=False: sent.append((t, alert)))
    try:
        c = detect.Incident("conn:container", "ops: prod container unreachable", "b <!-- devloop:fp=conn:container -->",
                            ("type:ops", "needs:user", "prio:P0"))
        devloop.file_incidents([c, inc("job:x:error")], False)
        assert sent == [("🚨 ops: prod container unreachable", True)]
        g.issues.append({"number": 1, "title": c.title, "body": c.body, "labels": []})
        devloop.file_incidents([c], False)
        assert len(sent) == 1  # already filed: no second alert
    finally:
        undo()


def test_two_incidents_link_one_issue_keep_both_markers():
    g = FakeGh([dict(ISSUE)])
    undo = patched(gh=g)
    try:
        lines = devloop.file_incidents([inc("job:recipes-research:error"), inc("job:recipes-research:delivery")], False)
        assert len(lines) == 2
        last = g.n("issue", "edit")[-1]
        body = last[last.index("--body") + 1]
        assert "fp=job:recipes-research:error" in body and "fp=job:recipes-research:delivery" in body
    finally:
        undo()


def test_self_update_rolls_back_broken_main():
    clean()
    (H / "app").symlink_to(Path(__file__).resolve().parents[1])
    calls, sent = [], []
    def run(cmd, **k):
        calls.append(cmd)
        if cmd[-1] == "HEAD":
            return subprocess.CompletedProcess(cmd, 0, "prevsha123456\n", "")
        if "py_compile" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "SyntaxError: bad")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    undo = patched(run=run, notify=lambda t, alert=False: sent.append((t, alert)))
    try:
        devloop.self_update()
        assert calls[-1][-1] == "prevsha123456" and "checkout" in calls[-1]
        assert sent and sent[0][1] is True and "SyntaxError" in sent[0][0]
        calls.clear()
        sent.clear()
        devloop.run = lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "abc\n", "")
        devloop.self_update()
        assert any(c[-1] == "status" for c in calls) and calls[-1][-1] == "status" and not sent
    finally:
        undo()
        (H / "app").unlink()


def test_settings_deny_secret_paths():
    st = json.loads(work.SETTINGS)
    deny, read = st["permissions"]["deny"], st["sandbox"]["filesystem"]["denyRead"]
    assert "Read(~/.git-credentials)" in deny and "Read(~/.aws/**)" in deny and "Read(~/projects/**)" in deny
    assert "~/.netrc" in read and "~/Library/CloudStorage" in read
    prof = work.checks_profile(Path("/private/tmp/wt"), Path("/private/tmp/h"))
    assert os.path.expanduser("~/.git-credentials") in prof and os.path.expanduser("~/projects") in prof
    assert '(literal "/bin/launchctl")' in prof and "com.apple.coreservices.appleevents" in prof
    net = work.checks_profile(Path("/w"), Path("/h"), net=True)
    assert "(deny network*)" in prof and 'localhost:*' in prof and 'remote tcp "*:443"' not in prof
    assert "(deny network*)" in net and 'remote tcp "*:443"' in net and "localhost" not in net and "mDNSResponder" in net
    for x in (prof, net):
        assert '(global-name "com.apple.SecurityServer")' in x
    assert work._inside(Path("~/projects/x/wt").expanduser(), work._SECRET_PATHS)
    assert not work._inside(H / "work" / "issue-7", work._SECRET_PATHS)  # the real worktree home is readable


def test_work_secret_in_diff_never_pushed():
    w = World(diff="+++ b/x.py\n+TOKEN = 'ghp_" + "a" * 36 + "'\n")
    assert w.go() == "failed:secrets"
    assert not any(c[:2] == ["git", "push"] for c in w.runs) and not w.n("pr", "create")
    assert any("secret pattern" in t for t in w.sent)
    assert World(diff="-old = 'ghp_" + "a" * 36 + "'\n+x = sorted(y, key=lambda v: v)\n").go() == "deployed"


def test_infra_failures_do_not_burn_attempts():
    for rc in (124, 127):
        w = World(agent_rc=rc)
        assert w.go() == "failed:agent"
        st = devloop.load_state()
        assert st["attempts"].get("7", {}).get(OL, 0) == 0 and st["consecutive_failures"] == 1 and _runs() == ["failed:agent"]
    w = World(agent_rc=1)
    assert w.go() == "failed:agent" and devloop.load_state()["attempts"]["7"] == {OL: 1}
    w = World(node=False)
    assert w.go() == "failed:setup" and not any(c[0] == "claude" for c in w.runs)
    st = devloop.load_state()
    assert st["attempts"].get("7", {}).get(OL, 0) == 0 and st["consecutive_failures"] == 1
    assert any("node" in t for t in w.sent)


def test_work_heartbeat_between_stages():
    w = World()
    assert w.go() == "deployed"
    assert len([c for c in w.runs if c[0] == "ssh" and "devloop_heartbeat" in c[-1]]) == 6  # setup..deploy
    assert json.loads((H / "heartbeat.json").read_text()) | {"ts": 0} == {"ts": 0, "state": "running", "stage": "deploy", "issue": 7}


def test_pick_label_glitch_does_not_escape():
    w = World(issues=[wi(7, "agent:auto", "prio:P2", author="mallory")])
    orig = w.gh
    w.gh = lambda *a, **k: (_ for _ in ()).throw(devloop.GhError("edit boom")) if a[:2] == ("issue", "edit") else orig(*a, **k)
    assert w.go() == "needs-user"
    w = World(state={"attempts": {"7": {OL: 2, "claude:": 1}}})
    w.gh = lambda *a, **k: (_ for _ in ()).throw(devloop.GhError("edit boom")) if a[:2] == ("issue", "edit") else World.gh(w, *a, **k)
    assert w.go() == "noop"


def test_predeploy_blind_snapshot_holds():
    w = World()
    o = detect.snapshot
    try:
        of = work.fingerprints
        work.fingerprints = lambda: (_ for _ in ()).throw(RuntimeError("prod snapshot unavailable"))
        try:
            assert w.go() == "merged-not-deployed" and not w.deploys
        finally:
            work.fingerprints = of
        detect.snapshot = lambda ssh, timeout=60: None
        try:
            work.fingerprints()
            raise AssertionError("no raise")
        except RuntimeError as e:
            assert "snapshot unavailable" in str(e)
    finally:
        detect.snapshot = o


def test_web_build_is_fixed_sandboxed_steps():
    calls = []
    def run(cmd, **k):
        calls.append((cmd, k))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    undo = patched(run=run)
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / ".personal-rainer/web/dist").mkdir(parents=True)
        _manifests(tree / ".personal-rainer/web")
        work.push_subset(tree, [".personal-rainer/web/src/a.ts"])
        assert not (tree / ".personal-rainer/web/dist").exists()  # cleared first, as build.sh does
        assert not any("build.sh" in " ".join(c) for c, _ in calls)
        ci, build, dep = calls
        assert ci[0][0] == "sandbox-exec" and ci[0][3:] == ["npm", "ci", "--ignore-scripts", "--silent"]
        assert 'remote tcp "*:443"' in ci[0][2] and 'remote tcp "*:443"' not in build[0][2]
        assert build[0][0] == "sandbox-exec" and build[0][-1] == "npm test && npm run build" and "(deny network*)" in build[0][2]
        for c, k in (ci, build):
            assert set(k["env"]) <= {"PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "HOME", "npm_config_cache"}
            assert k["cwd"].endswith(".personal-rainer/web")
        assert dep[0][:2] == ["sh", "./deploy.sh"] and ".personal-rainer/web/dist" in dep[1]["env"]["DEPLOY_PATHS"]
    finally:
        undo()
        shutil.rmtree(tree)


def test_run_kills_process_group_on_timeout():
    import time
    f = Path(tempfile.mkdtemp()) / "pid"
    t = time.time()
    p = devloop.run(["sh", "-c", f"sleep 30 & echo $! > {f}; wait"], timeout=1)
    assert p.returncode == 124 and time.time() - t < 10
    time.sleep(0.3)
    try:
        os.kill(int(f.read_text()), 0)
        raise AssertionError("the grandchild survived the timeout")
    except ProcessLookupError:
        pass


def test_work_cli_lock_and_guards():
    clean()
    import work as w_
    o, w_.work_one = w_.work_one, lambda dry_run=False, issue=None: "noop"
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            held = devloop._lock()
            assert devloop.main(["work"]) == 1 and "tick is running" in out.getvalue()
            held.close()
            (H / "STOP").write_text("")
            assert devloop.main(["work"]) == 1 and "STOP" in out.getvalue()
            (H / "STOP").unlink()
            (H / "HALTED").write_text("x")
            assert devloop.main(["work"]) == 1
            (H / "HALTED").unlink()
            for _ in range(2):
                devloop.record_run(devloop._now(), 1, "pr")
            assert devloop.main(["work"]) == 1 and "budget" in out.getvalue()
            clean()
            assert devloop.main(["work"]) == 0 and out.getvalue().endswith("noop\n")
            (H / "STOP").write_text("")
            assert devloop.main(["work", "--dry-run"]) == 0  # a dry run is read-only and always allowed
    finally:
        w_.work_one = o
        clean()


def test_digest_token_blocked():
    clean()
    devloop.save_state({**devloop.load_state(), "token_blocked": [3, 5]})
    undo = patched(gh=lambda *a, **k: "[]")
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "paste-your-token-here"
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            devloop.digest(True)
        assert "blocked on the Claude token: #3, #5" in out.getvalue()
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "real"
        undo2 = patched(notify=lambda t, alert=False: True)
        try:
            devloop.digest(False)
        finally:
            undo2()
        assert devloop.load_state()["token_blocked"] == []
    finally:
        undo()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
        clean()


GOOD_LOCK = {"lockfileVersion": 3, "packages": {"": {"name": "p"}, "node_modules/react": {
    "version": "19.3.0", "resolved": "https://registry.npmjs.org/react/-/react-19.3.0.tgz"}}}


def _manifests(web, deps=None, lock=None):
    web.mkdir(parents=True, exist_ok=True)
    (web / "package.json").write_text(json.dumps({"dependencies": deps or {"react": "^19.3.0", "@a/b": "npm:c@1"}}))
    (web / "package-lock.json").write_text(json.dumps(lock or GOOD_LOCK))


def test_npm_refusal_rules():
    assert work.npm_refusal(Path(work.HERE.parent / work.WEB)) is None  # the real manifests pass
    web = Path(tempfile.mkdtemp()) / "web"
    _manifests(web)
    assert work.npm_refusal(web) is None
    for spec in ("git+https://github.com/x/y.git", "github:x/y", "git://h/y", "file:../x", "link:../x",
                 "https://h/x.tgz", "http://h/x.tgz", "x/y", "x/y#main"):
        _manifests(web, deps={"evil": spec})
        assert "non-registry" in (work.npm_refusal(web) or ""), spec
    for res in ("git+ssh://git@github.com/x/y.git#abc", "https://evil.example/r.tgz", "../local", "file:x"):
        lock = json.loads(json.dumps(GOOD_LOCK))
        lock["packages"]["node_modules/react"]["resolved"] = res
        _manifests(web, lock=lock)
        assert "resolves outside" in (work.npm_refusal(web) or ""), res
    lock = {"lockfileVersion": 1, "dependencies": {"x": {"version": "github:x/y#abc"}}}
    _manifests(web, lock=lock)
    assert work.npm_refusal(web)
    _manifests(web)
    (web / ".npmrc").write_text("registry=https://evil.example/\n")
    assert ".npmrc" in work.npm_refusal(web)
    (web / ".npmrc").unlink()
    (web / "package-lock.json").unlink()
    assert "unreadable" in work.npm_refusal(web)


def test_npm_ci_refused_never_runs_npm():
    tree = Path(tempfile.mkdtemp())
    _manifests(tree / ".personal-rainer/web", deps={"evil": "github:x/y"})
    runs, sent = [], []
    undo = patched(run=lambda cmd, **k: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
                   notify=lambda t, alert=False: sent.append((t, alert)))
    try:
        try:
            work.npm_ci(tree)
            raise AssertionError("not refused")
        except work.GitError as e:
            assert "npm ci refused" in str(e)
        assert runs == [] and sent and sent[0][1] is True
        try:
            work.build_web(tree)  # after a merge: raises, so deploy() holds
            raise AssertionError("not refused")
        except work.GitError:
            pass
        assert runs == []
    finally:
        undo()
        shutil.rmtree(tree)


def test_diff_scan_pem_and_bearer():
    pk = "PRIVATE " + "KEY-----\n"  # split, so check_secrets does not flag this test
    assert work.secret_lines("+-----BEGIN OPENSSH " + pk) == 1
    assert work.secret_lines("+-----BEGIN RSA " + pk) == 1
    assert work.secret_lines("+-----BEGIN PUBLIC KEY-----\n") == 0
    assert work.secret_lines('+h = {"Authorization": f"Bearer {key}"}\n') == 0
    assert work.secret_lines('+h = "Bearer " + tok\n') == 0
    assert work.secret_lines("+Authorization: Bearer abcDEF0123456789._~+/=-xyz\n") == 1
    assert detect.redact("Bearer {key}") == "[redacted]"  # redaction itself stays wide


def test_err_keeps_whole_message_redacted():
    import work
    e = work.GitError("git push: To https://github.com/x/y.git\n ! [remote rejected] devloop/issue-1 (cannot lock ref) token=ghp_abcdefghijklmnopqrstuvwxyz0123456789")
    out = work._err(e)
    assert "remote rejected" in out and "\n" not in out
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in out


def main():
    tests = [(k, v) for k, v in globals().items() if k.startswith("test_") and callable(v)]
    n = 0
    for name, fn in tests:
        try:
            fn()
            n += 1
        except Exception as e:
            print(f"FAIL {name}: {e!r}")
            sys.exit(1)
    print(f"ok {n}")


if __name__ == "__main__":
    main()
