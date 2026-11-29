# The module contract

A module is any component that can be enabled or disabled: a data connector, a pipeline
feature or infrastructure. All have one shape: name, core flag, capabilities provided,
capabilities required, jobs owned.

- Capabilities name meaning, not vendor (`heart_metrics`, not a product's field), so a
  source can be swapped without touching its consumers. They form a closed enum, so a typo
  fails at import.
- A capability may have several providers. A gap exists only when every provider is off,
  and the report names all of them.
- Three indicators (`recovery_readiness`, `performance`, `nutrition_adherence`) are derived
  from capabilities, so switching a source off shows which signal degrades and why.

## Checked invariants

1. Every capability named is in the enum.
2. Every requirement is provided by some module.
3. No dependency cycle.
4. No core module is disabled.
5. The declared jobs match the scheduler's, each claimed exactly once.
6. Optional modules match the configuration.
7. A disabled module has no enabled jobs. The converse is allowed: one paused job is a
   legitimate action.

## The 19 modules

| Module | Core | Provides | Requires | Jobs |
|---|---|---|---|---|
| `cron-runner` | yes | scheduling | - | 0 |
| `memory` | yes | memory | - | 0 |
| `communications` | yes | delivery | - | 0 |
| `reporting` | yes | report | - | 2 |
| `council` | yes | review | - | 1 |
| `food-log` | yes | nutrition_intake | - | 3 |
| `housekeeping` | yes | observability | - | 5 |
| `garmin` | no | sleep, activity, heart_metrics, training_load | - | 1 |
| `withings` | no | body_composition | - | 1 |
| `wodconnect` | no | training_bookings | - | 1 |
| `fatsecret` | no | nutrition_intake | - | 4 |
| `portal` | no | management | - | 0 |
| `deals` | no | deals | - | 1 |
| `recipes` | no | recipes | - | 2 |
| `shopping` | no | shopping_list | meal_plan | 2 |
| `mealprep` | no | meal_plan | deals, recipes | 2 |
| `learning` | no | learnings | meal_plan | 1 |
| `lunch` | no | lunch_menu | - | 1 |
| `calendar` | no | schedule | - | 1 |
