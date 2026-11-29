# The DevOps dev loop

The Dev half of the DevOps loop. It runs on the development Mac under launchd, turns
detected prod problems into GitHub issues, works the routed issues with headless Claude
Code, and ships the fixes to prod without a human in the loop. This is a copy of the
private system's page: paths, host names and the repository name are placeholders. The
loop is currently halted (see the [README](../README.md)).

## What it is, and why it is on the Mac

Prod (the container) is the source of truth, and the old healer ran inside the container
it was meant to heal; it went quiet and stayed broken unnoticed. So the loop lives in a
different failure domain: the Mac. Detection is plain code with no LLM. The LLM only
diagnoses an issue that detection or the owner has already filed. The agent edits a
worktree and nothing else; the loop's own deterministic code does every push, merge,
deploy and ssh.

The code is in `devloop/` (dev-only, stdlib Python; `deploy.sh` never ships it):
`devloop.py` (CLI, state, guards, notify, digest), `detect.py`, `work.py`, `prompt.md`,
`checks.sh`, `launchd/`, `install.sh`, `test_devloop.py`. CI is `.github/workflows/checks.yml`.

## The tick (every 15 minutes)

`devloop.py tick`, started by launchd at load and every 900 s:

1. Take the lock (a second tick exits). If `STOP` exists, write a `stopped` heartbeat and exit.
2. Write the heartbeat locally and mirror it to prod (`derived/devloop_heartbeat.json`), for
   Rainer Ops to alert on a stale loop once it reads the file (not wired yet).
3. Detect: read prod over one `ssh` call (fresh `ops_health.json` is preferred, otherwise the raw
   sources) and file or link issues. An issue labelled `type:ops` and `devloop:deployed`
   whose fingerprint has cleared is closed, except while the container is unreachable (an
   unseen prod clears every fingerprint). A new P0 or `needs:user` incident is also sent as
   an alert when it is filed.
4. Work one issue, unless `HALTED` is set or the budget is spent.
5. Write the final heartbeat (`ok`, `halted`, or `degraded` when detection errored, work
   crashed or `gh` was unavailable), then update the runtime clone (`git fetch`, then detach
   at `origin/main`), so the loop runs the code it merged from the next tick. The new code
   must compile and run `devloop.py status`; if it does not, the clone goes back to the
   previous commit and an alert is sent, so a broken `main` cannot kill both agents.

## Routing of detected incidents

| Incident | Labels |
|---|---|
| Container unreachable (SSH or HTTP) | `type:ops needs:user prio:P0` |
| `gateway-default` crash-loop or `gateway_state` not `running` | `type:ops agent:claude prio:P1` |
| Job `last_status: error` or a `last_delivery_error` | `type:ops agent:auto prio:P2` |
| Hermes `errors.log` ERROR lines (24 h, grouped by logger, transient reconnects excluded) | `type:ops agent:auto prio:P3` |
| An `incidents.jsonl` line | `type:ops agent:auto prio:P2` |
| `ops_health.json` stale | `type:ops agent:auto prio:P2` |

Each incident has a fingerprint (`job:<name>:error`, ...) stored in the issue body as a marker,
so it is filed once. An open issue that names the job is linked rather than duplicated.

## Picking an issue

Open issues labelled `agent:auto` or `agent:claude`, not labelled `needs:user`, `needs:spec`,
`devloop:failed` or `devloop:deployed`, and with no open loop PR. Ordered by `prio:P0..P3`,
then oldest first. Only issues opened by the `gh`-authenticated owner
are worked; anything else gets `needs:user`.

## The pipeline

1. A fresh worktree on `devloop/issue-<n>` cut from `origin/main`, and `npm ci --ignore-scripts`
   for the web in the sandbox (below). No `node` on `PATH` is a setup failure with an alert.
2. The agent (`claude -p`, `prompt.md` plus the issue and the owner's last comments).
3. Gates: no diff, a FORBIDDEN path, an over-cap token count, or an added line matching a
   secret pattern (alerted, never pushed) is a failed attempt. The patterns
   are the redaction ones minus the generic `key=value`, plus a lone `-----BEGIN … PRIVATE KEY-----`
   line; `Bearer` needs a 20-character token, so `f"Bearer {key}"` passes.
4. Local checks (`sh devloop/checks.sh` in the sandbox, below).
5. Commit, push, PR with `Fixes #n` (`Refs #n` for a `type:ops` issue, which stays open until
   its fingerprint clears); wait for CI (up to 20 minutes); squash-merge.
6. Deploy only the PR's changed files under `deploy.sh`'s `DEPLOY_PATHS` roots, from a clean
   clone at the merge commit. A subset push can never delete a prod file. A PR that deletes a
   deployed file is merged but held (`needs:user` plus the exact command).
   When the web changed it is built first, by the loop's own fixed steps rather than the tree's
   `web/build.sh`: clear `dist`, `npm ci --ignore-scripts`, then `npm test && npm run build`, all
   sandboxed. The portal is restarted when `api/` or `web/` changed; if `DEVLOOP_RAINER_HOME` and
   `DEVLOOP_DOCKER` are unset the merge is held (`needs:user`) instead of deployed and rolled back.
   A pre-deploy detection that cannot read prod holds it too.
7. Verify: HTTP `/health`, `rainer_env` and `check_tree` on prod (run with Rainer's venv python; the system python has no yaml), portal loopback 200, and no new
   incident fingerprint.
8. On a failed verify: redeploy the previous versions of the same files, restart the portal if
   needed, and open and merge a `git revert` PR.

Outcomes in `runs.jsonl` and the digest: `deployed`, `rolled-back`, `merged-not-deployed`,
`needs-user` (the agent printed `DEVLOOP: NEEDS_USER` or the author is not the owner),
`failed:<stage>` (`setup`, `agent`, `tokens`, `no-diff`, `forbidden`, `secrets`, `checks`, `tamper`, or a git/CI/merge stage),
`blocked-token`, `gh-unavailable`, `noop`, `dry-run`.

## Guards

- **STOP** (`~/.rainer-devloop/STOP`): nothing runs; the heartbeat says `stopped`.
- **HALTED**: written after `DEVLOOP_MAX_CONSECUTIVE_FAILURES` (3) consecutive failed attempts
  (agent, checks, CI, deploy, verify) and announced at once. Detection and the heartbeat keep
  running; only work stops. A deployed success resets the counter.
- **Budget**: `DEVLOOP_MAX_RUNS_PER_HOUR` (2) and `DEVLOOP_MAX_RUNS_PER_DAY` (8) agent runs.
- **Per issue**: when a tier's attempts are used up the next tier takes over; with none left
  the issue gets `devloop:failed`. A setup failure or an agent exit of 124 (timeout) or 127
  (no `claude`) is infra and does not use up an attempt; it still counts toward HALTED.
- **Manual work.** `devloop.py work` (not `--dry-run`) takes the tick's lock and refuses while
  STOP or HALTED is set or the budget is spent.
- Timeouts: `DEVLOOP_AGENT_TIMEOUT` (1800 s) for the agent, 20 minutes for CI.

## Containment

- **Secret paths.** Read-denied to the agent (sandbox and permission rules) and to the checks
  sandbox: `~/.ssh`, `~/.config`, the Keychains, `~/.git-credentials`, `~/.netrc`, `~/.npmrc`,
  `~/.pypirc`, `~/.aws`, `~/.docker`, `~/.kube`, `~/.gnupg`, `~/.claude`, `~/.claude.json`,
  `~/projects`, `~/Documents`, `~/Desktop`, `~/Library/Mobile Documents` and
  `~/Library/CloudStorage`. The worktrees live under `~/.rainer-devloop`, outside all of them; the
  loop refuses to work if `DEVLOOP_HOME` puts them inside one.
- **Agent sandbox.** Every Bash command the agent runs is in Claude Code's OS sandbox: no network,
  no reads of the secret paths, no unsandboxed fallback (`failIfUnavailable`). Hooks are off, MCP
  is strict. The tool allow list is `Read(./**)`, `Edit(./**)`, `Write(./**)` (the worktree only),
  Glob, Grep and a few `python3 -m checks.*`, `tests.*`, `lib.*` (module self-checks), `git diff|status` and `npm test` commands;
  ssh, git push/commit, gh, curl and web tools are denied. Provider keys and `GH_TOKEN` are
  scrubbed from its environment; each key reaches only its own provider.
- **The loop never runs tree code unsandboxed.** Merged code is agent-written and the loop holds
  `gh`, ssh and the tokens. So `DEPLOY_PATHS` is parsed out of `deploy.sh` (FORBIDDEN) rather than
  imported from `check_tree`, `web/build.sh` is never run, and every command that executes tree
  content runs under one Seatbelt profile with an allowlisted environment and a throwaway HOME:
  `sh devloop/checks.sh`, `npm ci --ignore-scripts`, and the web `npm test && npm run build`.
  The profile: network only on localhost, no unix sockets (so no ssh-agent), no keychain
  (`com.apple.SecurityServer`), no reads of the secret paths, writes only to the tree (not its
  `.git`), the throwaway HOME and the temp dirs, and no `launchctl`, `open`, `osascript`, Launch
  Services or Apple Events, so nothing can hand a command to a process outside the sandbox.
  `npm ci` alone swaps localhost for outbound TCP 443 plus the mDNSResponder socket (DNS).
- **npm gate.** `--ignore-scripts` does not cover git dependencies: npm prepares one with a nested
  `npm install` that runs its scripts. So before any `npm ci`, the loop refuses the tree unless
  every `resolved` in `web/package-lock.json` is on `https://registry.npmjs.org/`, no lockfile
  `version` is a URL or spec, no `package.json` dependency or override is a git, github, file,
  link, URL or `user/repo` spec, and there is no `web/.npmrc`. Before the agent that is a setup
  failure with an alert; after a merge the deploy is held.
- **Tamper guard.** The worktree's gitlink and admin files are hashed before the agent runs and
  compared afterwards; a change is a `failed:tamper` and the tree is removed without trusting it.
- **Owner-only input.** Only the owner's issues and comments reach the agent or the router.
- **FORBIDDEN paths.** A diff touching `devloop/`, `.github/`, `deploy.sh`, `deploy/`, `cron/jobs.json`,
  `config.yaml`, `.personal-rainer/config.yaml`, `.env*`, `checks/check_secrets.py` or
  `config/model_routing.json` is a failed attempt. Changes to the loop's guards go through the owner.

## Model routing

The mapping is data: `.personal-rainer/config/model_routing.json` (deployed; Rainer Ops intends to
reuse it, but does not read it yet; the agent cannot edit it). It holds the providers, the router, the ordered tiers per
skill, the OpenRouter caps and the recorded evals.

- **Policy.** Ollama first. The generalist `deepseek-v4.1-flash` does routing and plain edits; a
  specialist is enabled only when an eval on real repo tasks shows it beating the generalist.
  Claude is the escalation tier. OpenRouter is configured for `debug` but disabled.
- **Skill.** One non-agentic call classifies an issue as `plain`, `code` or `debug`; an error gives
  `code`. It is cached in `state.json`. `agent:claude` lifts `plain` to `code`.
- **Tiers.** The first enabled tier whose attempts (kept per `provider:model`) are not used up. An
  OpenRouter tier is also skipped without a real key, without a `prices_per_mtok` entry for its
  model (no price, no spend cap), or past `daily_usd`. Every skill ends with
  a Claude tier. A run over `per_run_max_tokens` on OpenRouter counts as failed.
- **Claude token.** While `CLAUDE_CODE_OAUTH_TOKEN` is still the placeholder, an escalated issue gets
  one "escalation blocked" comment and is skipped. Run `claude setup-token` and paste the value
  into the env file.
- **Evals so far.** EVAL 1 (routing): the generalist matched the best specialist at 11/13. EVAL 2
  (code and debug): the generalist tied or beat three specialists, n=1 per cell, so none is enabled.

## Escalation and the digest

Every `runs.jsonl` row records provider, model, skill, `escalated` and the `reason` the previous
tier was left. The digest (`com.rainer.devloop.digest`, daily 08:30, its own agent so a broken
tick cannot suppress it) leads with one line:

- `devloop alive`, or
- `DEVLOOP STALLED`: the heartbeat is older than `DEVLOOP_STALL_MINUTES` (45) or missing,
- `DEVLOOP HALTED: <reason>`, or `DEVLOOP STOPPED`.

Then: `runs 24h` with outcome counts, `consecutive failures`, `escalations 24h` (count and up to
five `#n -> provider:model (reason)` items), `openrouter 24h` calls and USD when non-zero, a detect
error if any, the issues blocked on the Claude token (the list is cleared once a real token is in),
and the open `type:ops` issues. Delivery is `send_discord` in the container over ssh
to `DEVLOOP_DISCORD_CHANNEL` (ssh with `BatchMode` and a 10 s connect timeout); if that fails, `DEVLOOP_DISCORD_WEBHOOK`; alerts and failures also
raise a macOS notification.

## The env file

`~/.config/rainer-devloop/env` (mode 0600 in a 0700 directory, outside every repo). A process
environment variable of the same name wins. Keys (values are never documented here):

| Key | Use |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude escalation tier |
| `OPENROUTER_API_KEY` | OpenRouter tier |
| `DEVLOOP_RAINER_HOST` | Host for the reachability probe |
| `DEVLOOP_DISCORD_CHANNEL` | Digest and alert channel |
| `DEVLOOP_DISCORD_WEBHOOK` | Fallback delivery |
| `DEVLOOP_RAINER_HOME` | Prod compose directory, for the portal restart |
| `DEVLOOP_DOCKER` | The `docker` binary on the host |
| `DEVLOOP_NAS_SSH` | Optional: ssh target of the host for the portal restart (default `prod-host`) |
| `RAINER_SSH`, `DEVLOOP_OLLAMA_URL` | Optional: ssh target and Ollama URL (defaults in code) |
| `DEVLOOP_MAX_RUNS_PER_HOUR`, `_PER_DAY`, `DEVLOOP_MAX_CONSECUTIVE_FAILURES`, `DEVLOOP_STALL_MINUTES`, `DEVLOOP_AGENT_TIMEOUT` | Optional: guard limits |
| `DEVLOOP_CI_TIMEOUT` | Optional: seconds to wait for CI (default 1200, 20 minutes) |

## Install, stop, resume, uninstall

Prerequisites: `gh auth login` (scope `repo`) and `gh auth setup-git`; Ollama running locally; `claude`
in `~/.local/bin`.

```sh
sh devloop/install.sh                  # clones ~/.rainer-devloop/app (runtime) and repo (work clone) from GitHub
sh devloop/install.sh --from <path>    # clone a local checkout instead, origin is then set to GitHub
sh devloop/install.sh --uninstall      # boots out both agents, removes the plists; env file and state stay
```

The installer resolves `python3` and `node` with `command -v` (node's directory goes first on the
agents' `PATH`, since launchd's has no nvm or volta dirs) and renders the two plists into
`~/Library/LaunchAgents/`. Re-running it is safe: existing clones are untouched, and only missing
env keys are appended. Then edit the env file.

```sh
touch ~/.rainer-devloop/STOP      # stop everything (the heartbeat keeps saying "stopped")
rm ~/.rainer-devloop/STOP         # resume
rm ~/.rainer-devloop/HALTED       # clear a hard stop after fixing the cause
```

## Useful commands

Run from `~/.rainer-devloop/app` (or any checkout):

```sh
python3 devloop/devloop.py status             # heartbeat, state, HALTED, STOP
python3 devloop/devloop.py detect --dry-run   # what detection would file
python3 devloop/devloop.py work --dry-run     # which issue, skill and tier it would pick
python3 devloop/devloop.py digest --dry-run   # print the digest instead of sending it
python3 devloop/test_devloop.py               # the loop's own tests
```

Logs: `~/.rainer-devloop/logs/` (`launchd.*`, `digest.*`, one log per agent run, redacted).

## Known limits

- No branch named `devloop` may exist on GitHub: git cannot create `devloop/issue-N` beside it
  (a ref directory/file clash). The first live run (#1) failed at push for exactly this reason.
- Localhost is reachable from the checks sandbox (the API self-check needs a port).
- `/private/tmp` is writable from the checks sandbox.
- `npm ci` may reach any host on 443 and resolve any name; with the secret paths, keychain and
  ssh-agent closed there is nothing loop-held for it to send.
- A Mac that is asleep or off is the blind spot. It will be covered once Ops alerts on
  `derived/devloop_heartbeat.json` (not wired yet).
- A change to `web/build.sh` is not picked up by the loop: its steps are fixed in `work.build_web`.
- The debug eval was weak (n=1, and #9 was a poor debug test).
- Files a PR added stay on prod after a rollback (harmless and unreferenced; the comment names them).
