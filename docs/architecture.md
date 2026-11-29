# Architecture

Rainer is an agent stack built on Hermes Agent. Production is a container on a home server
and is the source of truth; the development checkout mirrors its data directory, so a
deploy is a file copy.

```
 development machine                      home server
 ┌───────────────────────┐   ssh    ┌─────────────────────────────┐
 │ dev loop (launchd)    │ ───────> │ agent container             │
 │  detect → issue →     │          │  gateway, scheduler, jobs   │
 │  agent → gates → ship │          │ portal sidecar              │
 └──────────┬────────────┘          │  management API and page    │
            │ GitHub issues, PRs    └─────────────────────────────┘
            v
        private repository and CI
```

## Parts

- **Gateway and scheduler** (Hermes): chat delivery and the scheduled jobs.
- **Pipeline**: Python stages for collecting, processing, analysing, delivering and
  monitoring. Collectors write raw data; later stages write derived data; hand-curated
  reference data is kept apart from both.
- **Module registry**: every component that can be switched on or off is declared once
  ([modules](modules.md)).
- **Weekly review**: five delegated agents, each with one viewpoint, in a single call.
- **Portal**: an HTTP API that also serves the management page.
- **Health signal**: a job writes a summary of job and gateway state, which the dev loop
  reads ([loop](devops-loop.md)).
