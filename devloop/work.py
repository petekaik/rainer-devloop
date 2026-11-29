"""The issue pipeline: pick one routed issue, run headless Claude Code on it, then ship it
deterministically — checks, PR, CI, squash-merge, subset deploy, verify, rollback."""
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
import urllib.request
from datetime import timedelta
from pathlib import Path
from time import sleep

import devloop as D
import detect

HERE = Path(__file__).resolve().parent
# DEPLOY_ROOTS comes from the *running* code's deploy.sh, parsed here (the same regex as
# check_tree.deploy_paths). Never import tree code: everything outside FORBIDDEN is agent-written
# once merged, and the loop's own process holds gh, ssh and the tokens. deploy.sh is FORBIDDEN, so
# no loop PR can change it, and self_update keeps the running code at origin/main.
_DP = re.search(r'DEPLOY_PATHS="\$\{DEPLOY_PATHS:-([^}]*)\}"', (HERE.parent / "deploy.sh").read_text(), re.S)
DEPLOY_ROOTS = _DP.group(1).split() if _DP else []
PRIO = {"prio:P0": 0, "prio:P1": 1, "prio:P2": 2, "prio:P3": 3}
SKIP = {"needs:user", "needs:spec", "devloop:failed", "devloop:deployed"}
FORBIDDEN = ("devloop/", ".github/", "deploy.sh", "deploy/", "cron/jobs.json", "config.yaml",
             ".personal-rainer/config.yaml", ".env", ".personal-rainer/checks/check_secrets.py",
             ".personal-rainer/config/model_routing.json")
ORIGIN = "https://github.com/owner/private-repo.git"
TRAILER = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
PR_TRAILER = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
# Claude Code 2.1: one argv item per rule, so a rule may contain spaces. `*` is a wildcard;
# `cd .personal-rainer && python3 -m checks.x` passes because each subcommand is checked
# and a cd inside the worktree is allowed by default.
# File tools are scoped to the worktree (cwd); the secret paths are denied on top.
ALLOWED = ["Read(./**)", "Edit(./**)", "Write(./**)", "Glob", "Grep", "Bash(python3 -m checks.*)", "Bash(python3 -m tests.*)", "Bash(python3 -m lib.*)",
           "Bash(python3 -m api --selfcheck)", "Bash(git diff*)", "Bash(git status*)", "Bash(npm test*)"]
DENIED = ["Bash(ssh:*)", "Bash(git push:*)", "Bash(git commit:*)", "Bash(gh:*)", "Bash(curl:*)", "WebFetch", "WebSearch"]
# The allow list filters command strings, not what runs: `python3 -m tests.x` runs code the agent
# wrote. So every Bash command runs in Claude Code's OS sandbox (Seatbelt): no network, no reads of
# credentials or loop state, and no way to run unsandboxed. claude itself stays outside it, so
# Ollama/Anthropic still work. Hooks off: the user's plugins have no business in a headless run.
# Not ~/.rainer-devloop: the worktree itself lives there (writes stay confined to cwd anyway).
# work_one refuses to run if the worktree lands under any of these.
_SECRET_FILES = ["~/.git-credentials", "~/.netrc", "~/.npmrc", "~/.pypirc", "~/.claude.json"]
_SECRET_DIRS = ["~/.ssh", "~/.config", "~/Library/Keychains", "~/.aws", "~/.docker", "~/.kube", "~/.gnupg",
                "~/.claude", "~/projects", "~/Documents", "~/Desktop", "~/Library/Mobile Documents",
                "~/Library/CloudStorage"]
_SECRET_PATHS = _SECRET_FILES + _SECRET_DIRS
SETTINGS = json.dumps({
    "disableAllHooks": True,
    "sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                "autoAllowBashIfSandboxed": False, "network": {"allowedDomains": []},
                "filesystem": {"denyRead": _SECRET_PATHS}},
    "permissions": {"deny": [f"Read({f})" for f in _SECRET_FILES] + [f"Read({d}/**)" for d in _SECRET_DIRS]}})
SCRUB = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK", "SSH_AGENT_PID")


def checks_profile(wt: Path, home: Path, net: bool = False) -> str:
    """Every command that runs tree code (checks, npm, the web build) gets this Seatbelt profile:
    no network except localhost (api --selfcheck binds a port), no unix sockets (ssh-agent), no
    keychain (SecurityServer), no reads of the secret paths, and writes only to an allowlist: the tree (not
    its `.git`, gitlink or directory), the throwaway HOME and the temp dirs. So no ~/.gitconfig, env
    file, user-site .pth or LaunchAgent. No launchctl, open or osascript, and no Launch Services or
    Apple Events, so nothing can hand a command to a process outside the sandbox.
    `net` (npm ci only) swaps localhost for outbound TCP 443 plus the mDNSResponder socket for DNS,
    the narrowest set npm needs (measured); every other socket, unix ones included, stays denied."""
    sub = lambda *ps: " ".join(f'(subpath "{p}")' for p in ps)  # noqa: E731
    wt = wt.resolve()
    return ("(version 1)(allow default)(deny network*)"
            + ('(allow network-outbound (remote tcp "*:443"))'
               '(allow network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))' if net else
               '(allow network-bind network-inbound (local ip "localhost:*"))'
               '(allow network-outbound (remote ip "localhost:*"))')
            + f"(deny file-read* {sub(*(os.path.expanduser(d) for d in _SECRET_PATHS))})"
            '(deny file-write* (subpath "/"))'
            f'(allow file-write* {sub(wt, home.resolve(), "/private/tmp", "/private/var/folders", "/dev")})'
            f'(deny file-write* (subpath "{wt}/.git"))'
            '(deny process-exec (literal "/bin/launchctl") (literal "/usr/bin/open") (literal "/usr/bin/osascript"))'
            '(deny mach-lookup (global-name "com.apple.coreservices.launchservicesd")'
            ' (global-name "com.apple.coreservices.appleevents"))'
            # SecurityServer is the one that blocks a keychain read on macOS 27 (measured); securityd for older
            '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd"))')


WEB, API = ".personal-rainer/web/", ".personal-rainer/api/"


class GitError(D.GhError):
    pass


def _labels(i: dict) -> set:
    return {l["name"] if isinstance(l, dict) else l for l in i.get("labels", [])}


def pick(issues: list[dict], open_pr_heads: set[str]) -> dict | None:
    c = [i for i in issues if _labels(i) & {"agent:auto", "agent:claude"} and not _labels(i) & SKIP
         and f"devloop/issue-{i['number']}" not in open_pr_heads]
    return min(c, key=lambda i: (min([PRIO.get(l, 4) for l in _labels(i)] + [4]),
                                 i.get("createdAt", ""), i["number"]), default=None)


ROUTING = json.loads((HERE.parent / ".personal-rainer/config/model_routing.json").read_text())


def tkey(t: dict) -> str:
    return f"{t['provider']}:{t['model']}"


def classify(issue: dict) -> str:
    """One non-agentic call to the router model; any error or odd answer is the table's default."""
    r = ROUTING["router"]
    crit = "\n".join(f"- {k}: {v}" for k, v in r["skills"].items())
    prompt = (f"Classify this issue into exactly one skill.\n{crit}\n\nTitle: {issue.get('title', '')}\n"
              f"Body: {(issue.get('body') or '')[:3000]}\n\nAnswer with one word: {', '.join(r['skills'])}.")
    try:
        base = D.cfg("DEVLOOP_OLLAMA_URL", ROUTING["providers"][r["provider"]]["base_url"])
        req = urllib.request.Request(
            base + "/v1/messages", method="POST",
            data=json.dumps({"model": r["model"], "max_tokens": 2000,  # the model thinks first
                             "messages": [{"role": "user", "content": prompt}]}).encode(),
            headers={"content-type": "application/json", "x-api-key": "ollama"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            blocks = json.load(resp)["content"]
        text = next(b["text"] for b in blocks if b.get("type") == "text").lower()
        words = re.findall(r"[a-z]+", text)
        return next((w for w in words if w in r["skills"]), r["default"])
    except Exception:
        return r["default"]


def _key(t: dict) -> str:
    k = D.cfg(ROUTING["providers"][t["provider"]].get("key_env", ""))
    return "" if D.placeholder(k) else k


def or_spend() -> float:
    return sum(r.get("usd") or 0 for r in D._runs(D._now() - timedelta(days=1)) if r.get("provider") == "openrouter")


def _usable(t: dict) -> bool:
    if not t.get("enabled", True):
        return False
    o = ROUTING["openrouter"]
    # no price, no run: the spend cap is only as good as the estimate
    return t["provider"] != "openrouter" or (bool(_key(t)) and t["model"] in o["prices_per_mtok"]
                                             and or_spend() < o["daily_usd"])


def next_tier(skill: str, attempts: dict) -> dict | None:
    return next((t for t in ROUTING["skills"][skill]["tiers"]
                 if _usable(t) and attempts.get(tkey(t), 0) < t["attempts"]), None)


def agent_env(tier: dict) -> dict | None:
    # the agent never holds GitHub or ssh credentials; the loop's own gh uses its keyring
    env = {k: v for k, v in os.environ.items() if k not in SCRUB + ("CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY")}
    pv, m = ROUTING["providers"][tier["provider"]], tier["model"]
    if tier["provider"] == "claude":
        tok = _key(tier)
        if not tok:
            return None
        env = {k: v for k, v in env.items() if not k.startswith("ANTHROPIC_")}
        env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
        return env
    if tier["provider"] == "ollama":
        env.update(ANTHROPIC_BASE_URL=D.cfg("DEVLOOP_OLLAMA_URL", pv["base_url"]), ANTHROPIC_AUTH_TOKEN=pv["auth_token"])
    else:
        key = _key(tier)
        if not key:
            return None
        env.update(ANTHROPIC_BASE_URL=pv["base_url"], ANTHROPIC_AUTH_TOKEN=key)
    env.update(ANTHROPIC_API_KEY="", ANTHROPIC_MODEL=m, ANTHROPIC_SMALL_FAST_MODEL=m)
    return env


def usage(out: str) -> tuple[str, int]:
    """`claude --output-format json` -> (result text, input+output tokens). Plain text passes through."""
    try:
        j = json.loads(out)
        u = j.get("usage") or {}
        return str(j.get("result", "")), int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0))
    except (ValueError, AttributeError, TypeError):
        return out, 0


def forbidden_paths(changed: list[str]) -> list[str]:
    return [p for p in changed if p.startswith(FORBIDDEN) or os.path.basename(p).startswith(".env")]


def _under(p: str) -> bool:
    return any(p == r or p.startswith(r + "/") for r in DEPLOY_ROOTS)


def deploy_subset(changed: list[str], deleted: list[str]) -> tuple[list[str], bool]:
    return [p for p in changed if _under(p)], any(_under(p) for p in deleted)


# ---- helpers ----

class Tamper(Exception):
    pass


# Every git call is hardened: a hostile tree must not get to run a hook or an fsmonitor, and paths
# come back unquoted (with -z where they are parsed) so a non-ASCII name cannot dodge FORBIDDEN.
HARDEN = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false")


def git(*a: str, cwd, timeout: int = 300, guard=None) -> str:
    """`guard` is (repo, wt, snapshot): the worktree's git metadata must still match it."""
    if guard and gitmeta(guard[0], guard[1]) != guard[2]:
        raise Tamper("the worktree's git metadata changed after the agent ran")
    p = D.run(["git", *HARDEN, *a], cwd=str(cwd), timeout=timeout)
    if p.returncode:
        raise GitError(f"git {a[0]}: {(p.stderr or p.stdout).strip()[:500]}")
    return p.stdout


def _err(e) -> str:
    """The whole error on one line, redacted: the first line alone hid a push rejection (#1)."""
    return detect.redact(" ".join(str(e).split()), limit=600)


def comment(n: int, text: str) -> None:
    try:
        D.gh("issue", "comment", str(n), "--body", text)
    except D.GhError:
        pass


def label(n: int, lab: str) -> str | None:
    """Never raises: a gh glitch must not turn a finished step into a failure. Returns the error."""
    try:
        D.gh("label", "create", lab)
    except D.GhError:
        pass  # exists
    try:
        D.gh("issue", "edit", str(n), "--add-label", lab)
    except D.GhError as e:
        return D._first(e)
    return None


def ssh(cmd: str, host: str | None = None, input=None, timeout: int = 120):
    return D.run(["ssh", *D.SSH_OPTS, host or D.cfg("RAINER_SSH", "prod-container"), cmd], input=input, timeout=timeout)


def ci_green(pr: str) -> bool:
    for _ in range(6):  # checks can take a moment to register after the PR opens
        try:
            D.gh("pr", "checks", pr, "--watch", "--fail-fast", timeout=D._int("DEVLOOP_CI_TIMEOUT", 1200))
            return True
        except D.GhError as e:
            if "no checks reported" not in str(e):
                return False
        sleep(20)
    return False  # never merge unchecked


def fingerprints() -> set[str]:
    snap = detect.snapshot(D.cfg("RAINER_SSH", "prod-container"))
    if snap is None:  # a blind baseline would make every incident look old (or new)
        raise RuntimeError("prod snapshot unavailable")
    conn = detect.probe(D.cfg("DEVLOOP_RAINER_HOST") or None)
    return {i.fp for i in detect.incidents_from(snap, conn, D._now(), D.load_state()["gateway_short"])[0]}


LOOPBACK = ("import sys, urllib.request as u\n"
            "r = u.urlopen('http://127.0.0.1:8787/', timeout=10)\n"
            "sys.exit(0 if r.status == 200 and '<html' in r.read(65536).decode('utf-8', 'replace').lower() else 1)\n")


# the container's system python3 has no yaml; Rainer's own venv is what its jobs run (#19 rolled back on this)
def verify(restarted: bool, pre_fps: set[str]) -> str | None:
    conn = detect.probe(D.cfg("DEVLOOP_RAINER_HOST") or None)
    if conn.get("ssh") is not True or conn.get("http") is not True:
        return f"probe: ssh={conn.get('ssh')} http={conn.get('http')}"
    if ssh("cd /srv/agent/.personal-rainer && ./venv/bin/python3 -m lib.rainer_env && ./venv/bin/python3 -m checks.check_tree").returncode:
        return "prod self-checks (rainer_env, check_tree) failed"
    if restarted:
        for _ in range(6):  # the portal needs a few seconds to come back
            if ssh("python3 -", input=LOOPBACK, timeout=30).returncode == 0:
                break
            sleep(5)
        else:
            return "portal loopback :8787/ did not answer 200 HTML"
    new = fingerprints() - pre_fps
    return f"new incident fingerprints: {sorted(new)}" if new else None


def portal_configured() -> bool:
    return bool(D.cfg("DEVLOOP_RAINER_HOME") and D.cfg("DEVLOOP_DOCKER"))


def restart_portal() -> str | None:
    home, docker = D.cfg("DEVLOOP_RAINER_HOME"), D.cfg("DEVLOOP_DOCKER")
    if not portal_configured():
        return "portal restart not configured (DEVLOOP_RAINER_HOME / DEVLOOP_DOCKER)"
    p = ssh(f"cd {shlex.quote(home)} && {shlex.quote(docker)} compose restart rainer-portal",
            host=D.cfg("DEVLOOP_NAS_SSH", "prod-host"), timeout=180)
    return f"portal restart exited {p.returncode}" if p.returncode else None


def push_subset(tree: Path, subset: list[str]) -> str | None:
    """Build web if needed (build_web, never the tree's build.sh), then
    `DEPLOY_PATHS=<files> sh ./deploy.sh --apply` from the deploy clone.
    deploy.sh mirrors only the subset entries that *equal* a MIRROR_DEFAULT root (deploy.sh ~l.138):
    these are files (plus web/dist, which is no mirror root), so MIRROR_PATHS is empty and nothing
    on prod can be deleted. MIRROR_PATHS is dropped from the env so an inherited one cannot widen it."""
    paths = list(subset)
    if any(p.startswith(WEB) for p in paths):
        build_web(tree)  # raises before anything is pushed
        paths.append(".personal-rainer/web/dist")
    env = {k: v for k, v in os.environ.items() if k != "MIRROR_PATHS"}
    env.update(DEPLOY_PATHS=" ".join(paths), RAINER_SSH=D.cfg("RAINER_SSH", "prod-container"))
    p = D.run(["sh", "./deploy.sh", "--apply"], cwd=str(tree), env=env, timeout=900)
    return f"deploy.sh exited {p.returncode}: {detect.redact((p.stderr or p.stdout)[-500:], 500)}" if p.returncode else None


def open_and_merge(branch: str, title: str, body: str) -> str:
    url = D.gh("pr", "create", "--title", title, "--body", body, "--head", branch, "--base", "main").strip()
    pr = url.rsplit("/", 1)[-1]
    if not ci_green(pr):
        D.gh("pr", "close", pr, "--delete-branch", "--comment", "devloop: CI red or no checks reported, closing.")
        raise GitError("ci")
    D.gh("pr", "merge", pr, "--squash", "--delete-branch")
    return json.loads(D.gh("pr", "view", pr, "--json", "mergeCommit"))["mergeCommit"]["oid"]


def gitmeta(repo: Path, wt: Path) -> dict:
    """What a hostile tree could repoint: the gitlink and the worktree's admin files."""
    meta = repo / ".git" / "worktrees" / wt.name
    out = {}
    for p in [wt / ".git"] + [meta / f for f in ("commondir", "gitdir", "HEAD", "config.worktree")]:
        out[str(p)] = ("link" if p.is_symlink() else hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file()
                       else "dir" if p.is_dir() else None)
    return out


def _drop_tree(repo: Path, path: Path) -> None:
    # rmtree then prune, never `git worktree remove`: that would trust the (maybe tampered) gitlink
    shutil.rmtree(path, ignore_errors=True)
    D.run(["git", *HARDEN, "worktree", "prune"], cwd=str(repo), timeout=60)


@functools.cache
def owner() -> str:  # the gh-authenticated user; sound while gh is logged in as the repo owner
    return D.gh("api", "user", "--jq", ".login").strip()


def sandboxed(argv: list[str], tree: Path, cwd: Path | None = None, net: bool = False, timeout: int = 1800):
    """Run tree code under checks_profile with an allowlisted env and a throwaway HOME."""
    home = Path(tempfile.mkdtemp(prefix="devloop-checks-"))
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TERM", "TMPDIR") if k in os.environ}  # allowlist
    env.update(HOME=str(home), npm_config_cache=str(home / "npm"))
    try:  # ponytail: the npm cache is thrown away each run; a shared one under DEVLOOP_HOME if downloads hurt
        return D.run(["sandbox-exec", "-p", checks_profile(tree, home, net), *argv],
                     cwd=str(cwd or tree), env=env, timeout=timeout)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def run_checks(wt: Path):
    return sandboxed(["sh", "devloop/checks.sh"], wt)


_REGISTRY = "https://registry.npmjs.org/"
# git/tarball/local specs: pacote prepares a git dep with a nested `npm install` that ignores
# --ignore-scripts, so only plain registry packages may reach npm ci
_BAD_SPEC = re.compile(r"^(git\+|git:|github:|gitlab:|bitbucket:|gist:|file:|link:|https?:)|^[\w.-]+/[\w.-]+(#.*)?$", re.I)


def _leaves(o, key=None):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from _leaves(v, k)
    elif isinstance(o, list):
        for v in o:
            yield from _leaves(v, key)
    else:
        yield key, o


def npm_refusal(web: Path) -> str | None:
    """Why the web's npm manifests may not reach `npm ci`, or None."""
    if (web / ".npmrc").exists():
        return "web/.npmrc exists (it can repoint the registry or git)"
    try:
        lock = json.loads((web / "package-lock.json").read_text())
        pkg = json.loads((web / "package.json").read_text())
    except (OSError, ValueError) as e:
        return f"package.json or package-lock.json unreadable: {type(e).__name__}"
    bad = sorted({str(v) for k, v in _leaves(lock) if k == "resolved" and not str(v).startswith(_REGISTRY)}
                 | {str(v) for k, v in _leaves(lock) if k == "version" and ":" in str(v)})
    if bad:
        return f"package-lock.json resolves outside {_REGISTRY}: {bad[:3]}"
    specs = [f"{k}={v}" for f in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies",
                                  "overrides") for k, v in _leaves(pkg.get(f) or {}) if _BAD_SPEC.search(str(v))]
    return f"package.json has non-registry dependencies: {specs[:3]}" if specs else None


def npm_ci(tree: Path):
    """No lifecycle scripts, registry packages only, and in the sandbox (443 and DNS only, secrets
    off): the manifests are tree content. Raises on a refused tree: a setup failure before the agent,
    a hold after a merge."""
    if why := npm_refusal(tree / WEB):
        D.notify(f"⛔ devloop: npm ci refused: {why}", alert=True)
        raise GitError(f"npm ci refused: {why}")
    return sandboxed(["npm", "ci", "--ignore-scripts", "--silent"], tree, tree / WEB, net=True, timeout=900)


def build_web(tree: Path) -> None:
    """web/build.sh's steps, fixed here because build.sh is tree content: clear dist (so a failure
    leaves none and deploy.sh refuses), npm ci, npm test, npm run build. Keep in step with build.sh."""
    shutil.rmtree(tree / WEB / "dist", ignore_errors=True)
    if npm_ci(tree).returncode:
        raise GitError("web build: npm ci failed")
    if sandboxed(["sh", "-c", "npm test && npm run build"], tree, tree / WEB, timeout=900).returncode:
        raise GitError("web build: npm test or npm run build failed")


def needs_node() -> str | None:
    return None if shutil.which("node") and shutil.which("npm") else "node/npm not on PATH (re-run install.sh)"


def _inside(p: Path, roots) -> bool:
    p = p.resolve()
    return any(p == r or r in p.parents for r in (Path(os.path.expanduser(x)).resolve() for x in roots))


# The fingerprint-free subset of detect's patterns: a match in an added line stops the push. The
# generic `key=value` pattern stays out: `sorted(key=lambda ...)` would fail every PR.
# Bearer needs a real-looking token here, so `f"Bearer {key}"` passes; a lone PEM header line counts.
_DIFF_SECRETS = [re.compile(detect._SECRETS.pattern.replace(r"|Bearer\s+\S+", r"|Bearer\s+[A-Za-z0-9._~+/=-]{20,}"), re.S),
                 re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), detect._KEYED[0][0], detect._KEYED[1][0]]
assert "Bearer\\s+\\S+" not in _DIFF_SECRETS[0].pattern


def secret_lines(diff: str) -> int:
    return sum(1 for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")
               and any(p.search(l) for p in _DIFF_SECRETS))


# ---- the pipeline ----

def work_one(dry_run: bool = False, issue: int | None = None) -> str:
    try:
        issues = json.loads(D.gh("issue", "list", "--state", "open", "--limit", "200",
                                 "--json", "number,title,body,author,labels,createdAt,comments") or "[]")
        heads = {p["headRefName"] for p in json.loads(
            D.gh("pr", "list", "--state", "open", "--limit", "200", "--json", "headRefName") or "[]")}
        me = owner()
    except D.GhError as e:
        print(f"gh unavailable: {D._first(e)}")
        return "gh-unavailable"
    if issue is not None:
        issues = [i for i in issues if i["number"] == issue]
    st, blocked = D.load_state(), False
    while (it := pick(issues, heads)) is not None:
        issues.remove(it)
        n = it["number"]
        if (it.get("author") or {}).get("login") != me:  # owner-only input: only the owner's words reach the agent or the router
            if dry_run:
                print(f"pick #{n}: author is not {me}, would hand to the user")
            else:
                label(n, "needs:user")
                comment(n, f"devloop: not run, this issue was not opened by {me}. Re-file it, or fix it by hand.")
            return "needs-user"
        skill = st.get("skills", {}).get(str(n))
        if skill not in ROUTING["skills"]:
            skill = classify(it)
            if not dry_run:  # a dry run must not write state
                st.setdefault("skills", {})[str(n)] = skill
                D.save_state(st)
        if skill == "plain" and "agent:claude" in _labels(it):
            skill = "code"
        t = next_tier(skill, st["attempts"].get(str(n), {}))
        if t is None:
            if not dry_run:
                label(n, "devloop:failed")
            continue
        env = agent_env(t)
        if env is None:  # skip to a runnable issue rather than starve behind this one
            blocked = True
            if not dry_run and n not in st.setdefault("token_blocked", []):
                comment(n, "devloop: escalation blocked: Claude token not installed.")
                st["token_blocked"].append(n)
                D.save_state(st)
            continue
        break
    else:
        return "blocked-token" if blocked else "noop"
    if dry_run:
        print(f"pick #{n} skill={skill} tier={tkey(t)} {it['title']}")
        return "dry-run"

    repo, wt, stage, outcome = D.HOME / "repo", D.HOME / "work" / f"issue-{n}", "setup", None
    tk, usd = tkey(t), None
    first = next(x for x in ROUTING["skills"][skill]["tiers"] if _usable(x))
    # why the previous tier was left, read now: fail() overwrites it with this run's own failure
    escalated = t is not first
    left = st.get("reasons", {}).get(str(n), "") if escalated else ""
    branch = f"devloop/issue-{n}"

    def fail(stage: str, why: str = "", burn: bool | None = None) -> str:
        """`burn`: count it against the tier. An infra failure (setup, agent rc 124/127) does not,
        but it still counts toward HALTED and the budget."""
        s = D.load_state()
        a = s["attempts"].setdefault(str(n), {})
        if burn is None:
            burn = stage != "setup"
        if burn:
            a[tk] = a.get(tk, 0) + 1
        s.setdefault("reasons", {})[str(n)] = f"failed:{stage} x{a.get(tk, 0)}"
        D.save_state(s)
        comment(n, f"devloop: attempt failed at **{stage}** (tier {tk}). {why}".strip())
        D.note_failure(f"#{n} {stage}: {why}"[:300])
        return f"failed:{stage}"

    def beat(s: str) -> None:  # a long tick must not look STALLED
        D.heartbeat("running", stage=s, issue=n)

    try:
        beat(stage)
        if why := needs_node():
            D.notify(f"⛔ devloop: {why}; no work until it is fixed", alert=True)
            raise GitError(why)
        if _inside(wt, _SECRET_PATHS):
            raise GitError(f"the worktree {wt} is under a read-denied path; move DEVLOOP_HOME")
        (D.HOME / "work").mkdir(parents=True, exist_ok=True)
        if not (repo / ".git").exists():
            git("clone", "-q", ORIGIN, str(repo), cwd=D.HOME, timeout=600)
        git("fetch", "-q", "origin", cwd=repo)
        _drop_tree(repo, wt)
        git("worktree", "add", "-B", branch, str(wt), "origin/main", cwd=repo)
        guard = (repo, wt, gitmeta(repo, wt))  # from here on the tree is hostile-touched
        if (wt / WEB / "package-lock.json").exists() and npm_ci(wt).returncode:  # the checks have no network
            raise GitError("npm ci failed")

        stage = "agent"
        beat(stage)
        cmts = "\n\n".join(f"**{me}**: {c.get('body', '')}" for c in [
            c for c in (it.get("comments") or []) if (c.get("author") or {}).get("login") == me][-10:])
        prompt = (HERE / "prompt.md").read_text() + f"\n\n# Issue #{n}: {it['title']}\n\n{it.get('body') or ''}\n\n" \
                                                    f"## Last comments\n\n{cmts or '(none)'}\n"
        model = t["model"] if t["provider"] == "claude" else ""
        argv = ["claude", "-p", prompt, "--output-format", "json", "--permission-mode", "acceptEdits",
                "--allowedTools", *ALLOWED, "--disallowedTools", *DENIED,
                "--settings", SETTINGS, "--strict-mcp-config", "--no-session-persistence"] + (["--model", model] if model else [])
        p = D.run(argv, cwd=str(wt), env=env, timeout=D._int("DEVLOOP_AGENT_TIMEOUT", 1800))
        out, tokens = usage(p.stdout or "")
        if t["provider"] == "openrouter":
            pr = ROUTING["openrouter"]["prices_per_mtok"][t["model"]]  # _usable refuses an unpriced model
            usd = round(tokens * max(pr["in"], pr["out"]) / 1e6, 4)  # ponytail: upper bound, one token total
        (D.HOME / "logs").mkdir(parents=True, exist_ok=True)
        (D.HOME / "logs" / f"issue-{n}-{D._now():%Y%m%dT%H%M%S}.log").write_text(
            detect.redact(f"$ rc={p.returncode}\n{out}\n--- stderr\n{p.stderr}", limit=200000))
        m = re.search(r"DEVLOOP: NEEDS_USER(.*)", out)
        if m:
            label(n, "needs:user")
            comment(n, f"devloop: the agent needs you:{detect.redact(m.group(1), 1500)}")
            outcome = "needs-user"
            return outcome
        if p.returncode:  # 124 timeout, 127 no claude: infra, not the tier's fault
            outcome = fail("agent", f"claude exited {p.returncode}", burn=p.returncode not in (124, 127))
            return outcome
        if t["provider"] == "openrouter" and tokens > ROUTING["openrouter"]["per_run_max_tokens"]:
            outcome = fail("tokens", f"{tokens} tokens over the per-run cap")
            return outcome

        git("add", "-A", cwd=wt, guard=guard)
        changed = [p for p in git("diff", "--cached", "--name-only", "--no-renames", "-z", cwd=wt, guard=guard).split("\0") if p]
        if not changed:
            outcome = fail("no-diff")
            return outcome
        bad = forbidden_paths(changed)
        if bad:
            outcome = fail("forbidden", f"touched {bad}")
            return outcome
        # a token in the diff must never reach a push
        hits = secret_lines(git("diff", "--cached", "--text", "--no-ext-diff", "--no-textconv", cwd=wt, guard=guard))
        if hits:
            D.notify(f"⛔ devloop #{n}: {hits} added line(s) match a secret pattern; not pushed", alert=True)
            outcome = fail("secrets", f"{hits} added line(s) match a secret pattern; the diff was thrown away")
            return outcome
        beat("checks")
        c = run_checks(wt)
        git("status", "--porcelain", cwd=wt, guard=guard)  # re-checks the metadata after the checks
        if c.returncode:
            tail = detect.redact((c.stdout + c.stderr)[-3000:], 3000)
            outcome = fail("checks", f"\n\n```\n{tail}\n```")
            return outcome

        stage = "pr"
        beat(stage)
        summary = detect.redact(out.strip().split("\n\n")[-1].strip(), limit=4000) or "(no summary)"
        title = f"fix: {it['title']} (#{n})"
        git("commit", "-q", "-m", f"{title}\n\n{summary}\n\n{TRAILER}", cwd=wt, guard=guard)
        git("push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}", cwd=wt, guard=guard)
        stage = "ci"
        beat(stage)
        # a type:ops issue stays open until detection sees its fingerprint clear
        ref = "Refs" if "type:ops" in _labels(it) else "Fixes"
        sha = open_and_merge(branch, title, f"{summary}\n\n{ref} #{n}\n\n{PR_TRAILER}")
        stage = "deploy"
        beat(stage)
        outcome = deploy(n, sha, repo)
        return outcome
    except D.GhError as e:
        outcome = fail(stage, _err(e))
        return outcome
    except Tamper as e:
        D.notify(f"⛔ devloop #{n}: {e}; attempt thrown away", alert=True)
        outcome = fail("tamper", str(e))
        return outcome
    except Exception as e:
        outcome = fail(stage, f"{type(e).__name__}: {_err(e)}")
        return outcome
    finally:
        _drop_tree(repo, wt)
        if outcome is not None:  # an agent ran (or was about to): count it against the budget
            D.record_run(D._now(), n, outcome, provider=t["provider"], model=t["model"], skill=skill,
                         escalated=escalated, reason=left,
                         **({"usd": usd} if usd is not None else {}))


def hold(n: int, sha: str, subset: list[str], why: str, failed: bool = True) -> str:
    """Merged but not deployed: prod is untouched, so hand the exact command to the user."""
    if err := label(n, "needs:user"):
        why += f" (and labelling needs:user failed: {err})"
    cmd = f'DEPLOY_PATHS="{" ".join(subset)}" ./deploy.sh --apply' if subset else \
        f'DEPLOY_PATHS="<the files from git diff --name-only {sha[:10]}^ {sha[:10]} under DEPLOY_PATHS>" ./deploy.sh --apply'
    comment(n, f"devloop: merged as {sha[:10]} but **not deployed**: {why}\n\nDeploy it from a clean checkout of "
               f"{sha[:10]} with `{cmd}` (run it without `--apply` first to read the plan).")
    if failed:
        D.note_failure(f"#{n} deploy: {why}"[:300])
    D.notify(f"⚠️ devloop merged #{n} but did not deploy it: {why}", alert=True)
    return "merged-not-deployed"


def deploy(n: int, sha: str, repo: Path) -> str:
    tree, subset = D.HOME / "work" / "deploy", []
    try:
        try:
            git("fetch", "-q", "origin", cwd=repo)
            z = git("diff", "--name-status", "--no-renames", "-z", f"{sha}^", sha, cwd=repo).split("\0")
            rows = [z[i:i + 2] for i in range(0, len(z) - 1, 2)]  # status, path (no renames: always pairs)
            changed = [r[1] for r in rows if r[0] != "D"]
            added = {r[1] for r in rows if r[0] == "A"}
            gone = [r[1] for r in rows if r[0] == "D" and _under(r[1])]
            subset, needs_user = deploy_subset(changed, gone)
            odd = [r[1] for r in rows if re.search(r"\s", r[1])]
            if odd:  # deploy.sh word-splits DEPLOY_PATHS
                return hold(n, sha, [], f"a changed path has whitespace: {odd}", failed=False)
            if needs_user:
                return hold(n, sha, subset, f"it deletes deployed files {gone}; push the rest with the command "
                                            "below, then remove those with a full `./deploy.sh --apply`", failed=False)
            if subset:
                # a clone, not a worktree: deploy.sh insists on `[ -d .git ]`, and a worktree's .git is a file.
                shutil.rmtree(tree, ignore_errors=True)
                git("clone", "-q", "--shared", "--no-checkout", str(repo), str(tree), cwd=D.HOME)
                git("checkout", "-q", "--detach", sha, cwd=tree)
                restart = any(p.startswith((API, WEB)) for p in subset)
                if restart and not portal_configured():  # a restart we cannot do is no reason to roll back
                    return hold(n, sha, subset, "portal restart not configured (DEVLOOP_RAINER_HOME / DEVLOOP_DOCKER)",
                                failed=False)
                pre = fingerprints()
                why = push_subset(tree, subset)
        except Exception as e:
            return hold(n, sha, subset, f"{type(e).__name__}: {_err(e)}")
        if subset:
            try:
                why = why or (restart_portal() if restart else None) or verify(restart, pre)
            except Exception as e:
                why = f"verify crashed: {type(e).__name__}: {_err(e)}"
            if why:
                return rollback(n, sha, repo, tree, subset, added, restart, why)
        label(n, "devloop:deployed")
        comment(n, f"devloop: merged {sha[:10]} and deployed {subset or 'nothing (no deployed path changed)'}; verify passed.")
        D.note_success()
        return "deployed"
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def rollback(n, sha, repo, tree, subset, added, restart, why) -> str:
    notes = []

    def step(name, fn) -> bool:  # every step runs and reports; none can stop the label and the alert
        try:
            err = fn()
        except Exception as e:
            err = f"{type(e).__name__}: {_err(e)}"
        notes.append(f"{name}: {'FAILED ' + err if err else 'ok'}")
        return not err

    back = [p for p in subset if p not in added]  # an added file does not exist at the parent
    if step("checkout parent", lambda: git("checkout", "-q", "-f", "--detach", f"{sha}^", cwd=tree) and None) and back:
        step("redeploy parent's files", lambda: push_subset(tree, back))
    if restart:
        step("portal restart", restart_portal)
    rt, branch = D.HOME / "work" / f"revert-{n}", f"devloop/revert-{n}"

    def revert():
        try:
            _drop_tree(repo, rt)
            git("worktree", "add", "-B", branch, str(rt), "origin/main", cwd=repo)
            git("revert", "--no-commit", sha, cwd=rt)
            git("commit", "-q", "-m", f"revert: {sha[:10]} (#{n}), verify failed\n\n{why}\n\n{TRAILER}", cwd=rt)
            git("push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}", cwd=rt)
            open_and_merge(branch, f"revert: devloop fix for #{n}", f"Verify failed after deploy: {why}\n\nRefs #{n}\n\n{PR_TRAILER}")
        finally:
            _drop_tree(repo, rt)

    step("revert PR", revert)
    left = sorted(p for p in added if p in subset)
    step("label", lambda: label(n, "devloop:failed"))
    comment(n, f"devloop: verify failed after deploying {sha[:10]}: {why}\n\nRollback: {'; '.join(notes)}."
               + (f"\n\nAdded files left on prod (harmless, unreferenced): {left}" if left else ""))
    D.note_failure(f"#{n} verify: {why}"[:300])
    D.notify(f"⚠️ devloop rolled back #{n}: {why} ({'; '.join(n_ for n_ in notes if 'FAILED' in n_) or 'all steps ok'})", alert=True)
    return "rolled-back"
