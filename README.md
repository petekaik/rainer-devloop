# rainer-devloop

A small autonomous fix-and-ship loop for one production system, with the limits written in code.

The system it maintains, Rainer, is a personal agent that runs scheduled jobs in a
container on a home server. The earlier self-repair component ran inside that container,
stopped working, and nobody noticed. This loop replaces it. It runs on a separate machine
(a Mac, under launchd), turns production failures into GitHub issues, lets a coding agent
attempt a fix, and ships the fix only if fixed code can prove it is safe to.

This repository is a published copy of the loop and a description of the system around it.
The system's own code, data and configuration are private.

## Gated autonomy

| Step | Who does it |
|---|---|
| Detect failures on production and file issues | Plain code, no LLM |
| Choose which issue to work | Plain code: labels, priority, age; only the owner's issues and comments |
| Classify the issue and pick a model tier | One model call, then a routing table |
| Write the fix | A coding agent (Claude Code CLI), in a throwaway git worktree, in an OS sandbox with no network and no credentials |
| Reject the diff | Plain code: protected paths, secret patterns, token cap, tampering with git metadata |
| Test, commit, open the PR, wait for CI, merge | Plain code |
| Deploy the changed files, then check production | Plain code |
| Roll back and open a revert PR if the check fails | Plain code |

The agent cannot push, merge, deploy or reach production. It also cannot edit the loop,
the CI workflow, the deploy script, the job definitions, the configuration files or the
secret scanner. After three consecutive failed attempts the loop stops working issues until
a person clears the stop.

## What happened when it ran

**Not published:** everything in this section comes from the private repository, its pull
requests and the loop's local run log, so you cannot check it here. The code that enforces
the gates and the stop rule is in this repository.

The log covers 19 runs between
2026-11-07 and 2026-11-09 (UTC). Pull request numbers refer to the private repository.

| Outcome of a run | Runs (not published) |
|---|---|
| Fix merged, deployed and verified | 9 |
| Merged, deployed, failed verification, rolled back | 1 |
| Stopped and handed to the owner | 5 |
| Rejected: local checks failed | 2 |
| Rejected: touched a protected path | 1 |
| Failed at push | 1 |

- **10 issue fixes were merged by the loop** (#35, #38, #39, #40, #42 to #47). 9 stayed.
- **1 was reverted automatically** (#35, by #36). The fix was not the cause: the loop's
  production check ran the wrong Python interpreter. The rollback worked as designed, the
  check was corrected outside the loop (#37), and the same issue shipped again (#39).
- The failed push was a branch naming clash (a branch called `devloop` blocks
  `devloop/issue-N`).
- One of the 9 deployed runs used the escalation model (Claude) because the owner used up
  the cheaper tier's attempts on purpose to test that path. The other 8 used
  `deepseek-v4.1-flash` served through Ollama.
- **The loop has been halted since 2026-11-09** after three consecutive failed attempts.
  Detection and issue filing keep running. No issue has been worked since.

The loop's tests: 85, in `devloop/test_devloop.py`. The private system has 28 scheduled
jobs ([list](docs/jobs.md)) and 19 modules, 7 core and 12 optional ([contract](docs/modules.md)).

## Who did what

The pull request numbers in this section are private and not published.

- **The owner** set the goal and the boundaries: where the loop runs, what the agent may
  not touch, model order (cheap first, Claude as escalation), and the issues that need a
  person. Bugs in the loop found between runs were fixed outside it (#33, #34, #37).
- **Claude Code, directed by the owner,** wrote the loop itself (#32).
- **The loop's agent** wrote the issue fixes listed above.
- **Plain code** did every push, merge, deploy, check and rollback.

## What is untested or missing

- The OpenRouter tier is configured but disabled and has never run.
- No alert yet fires if the loop's heartbeat goes stale; a Mac that is off is a blind spot.
- The tests use fakes for `git`, `gh`, `ssh` and the agent. The private repository's CI
  does not run them; this one does.
- macOS only: containment uses Seatbelt.
- Localhost and `/private/tmp` stay reachable from the checks sandbox, and `npm ci` may
  reach any host on port 443.
- Two days of live runs on one system is a small sample. No claim about other codebases.

## Running it

```sh
python3 devloop/test_devloop.py
```

The tests need Python 3.12 and nothing else from the private system. Running the loop does
not work from this copy alone: `deploy.sh` is a stub, `devloop/checks.sh` calls checks that
live in the private repository, and host names, paths and the repository name are
placeholders. The web `package.json` and lockfile are included because a test reads them.

## Contents

- `devloop/`: the loop, its tests, the agent prompt, installer and launchd templates
- [docs/devops-loop.md](docs/devops-loop.md): how the loop works, guard by guard
- [docs/architecture.md](docs/architecture.md): the system it maintains
- [docs/modules.md](docs/modules.md): the module contract
- [docs/jobs.md](docs/jobs.md): the scheduled jobs

## License

[MIT](LICENSE).
