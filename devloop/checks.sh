#!/bin/sh
# The repo's check list (CLAUDE.md), run by CI and by the dev loop. Run from the repo root.
# Excluded: lib.rainer_config (container only), npm run e2e (needs the QA stack).
# Also excluded: checks.check_config_sync (prod-vs-capture drift, which no code PR can fix).
set -e
root=$(pwd)
cd .personal-rainer
for m in checks.check_secrets checks.check_tree checks.check_council checks.check_modules \
  checks.check_fixtures "api --selfcheck" tests.test_plan \
  tests.test_meal_adapt tests.test_diet_classifier tests.test_module_gates \
  tests.test_nutrition_targets tests.test_deals_parse tests.test_recipe_corpus \
  tests.test_recipe_review tests.test_sheet_writer tests.test_offline_pipeline; do
  echo "== $m"
  python3 -m $m
done
if command -v node >/dev/null 2>&1; then
  echo "== web npm test"
  (cd web && { [ -d node_modules ] || npm ci --silent; } && npm test)
else
  echo "SKIP web npm test (no node)"
fi
cd "$root"
echo "== qa_seed --self-check"
python3 deploy/qa_seed.py --self-check
echo "ALL CHECKS PASSED"
