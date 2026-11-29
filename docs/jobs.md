# Scheduled jobs

The 28 jobs, with cron schedules in the server's local time. Names and schedules
only; prompts and delivery targets are private. "Agent" jobs run a model; "script" jobs
run plain code.

| Job | Schedule | Kind | Module |
|---|---|---|---|
| `mealprep-optimize` | `40 6 * * *` | agent | mealprep |
| `shopping-list` | `45 6 * * *` | agent | shopping |
| `recipes-research` | `0 10 * * 2` | agent | recipes |
| `learning-loop` | `0 22 * * *` | agent | learning |
| `reporting-evening` | `0 21 * * 1-5` | agent | reporting |
| `reporting-morning` | `0 9 * * 1-5` | agent | reporting |
| `fatsecret-upsync` | `*/15 * * * *` | script | fatsecret |
| `fatsecret-downsync` | `0 20 * * *` | script | fatsecret |
| `fatsecret-reconcile` | `0 3 * * 1` | script | fatsecret |
| `food-log-macros` | `*/5 * * * *` | script | food-log |
| `food-log-poll` | `*/5 * * * *` | script | food-log |
| `food-log-reconcile` | `*/5 * * * *` | script | food-log |
| `housekeeping-monitor-nutrition` | `*/30 * * * *` | script | housekeeping |
| `council-weekly` | `0 18 * * 0` | agent | council |
| `housekeeping-prune-logs` | `23 4 * * *` | script | housekeeping |
| `housekeeping-prune-state` | `41 4 * * *` | script | housekeeping |
| `housekeeping-reconcile-config` | `*/15 * * * *` | script | housekeeping |
| `garmin-collect` | `0 8,20 * * *` | script | garmin |
| `withings-collect` | `0 8,20 * * *` | script | withings |
| `calendar-collect` | `0 8,20 * * *` | script | calendar |
| `fatsecret-collect` | `0 8,20 * * *` | script | fatsecret |
| `deals-collect` | `0 8,20 * * *` | script | deals |
| `lunch-collect` | `0 8,20 * * *` | script | lunch |
| `shopping-collect` | `0 8,20 * * *` | script | shopping |
| `recipes-collect` | `0 8,20 * * *` | script | recipes |
| `wodconnect-collect` | `0 8,20 * * *` | script | wodconnect |
| `mealprep-plan` | `30 6 * * *` | script | mealprep |
| `housekeeping-ops-health` | `*/5 * * * *` | script | housekeeping |
