#!/usr/bin/env bash
# One app image per run. Hard-coded ports and project names are used by the
# feature smoke tests, so run only on a fresh, disposable GitHub-hosted VM.
set -Eeuo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] || {
  echo "This integration run requires a disposable GitHub-hosted runner." >&2
  exit 1
}
# Report the failing location even when the reviewer can read only check annotations.
# Never echo commands, environment variables or provider replies in an annotation.
trap 'echo "::error file=.github/scripts/rj_quality/integration.sh,line=$LINENO::Integration failed on line $LINENO"' ERR
here=$(dirname "$0")
selected=" ${1:?Missing test plan} "
includes() { [[ "$selected" == *" $1 "* ]]; }
# A successful shell exit alone cannot prove that every selected block ran.
complete_suite() {
  echo "Completed integration suite $1"
  printf '%s=success\n' "$1" >> "${GITHUB_OUTPUT:?Missing Actions step output}"
}

wait_for_app() {
  curl -fsS --retry 120 --retry-delay 3 --retry-all-errors --max-time 10 --retry-max-time 360 \
    http://127.0.0.1:8080/api/health | jq -e '.status == "ok"'
}

start_stack() {
  local project=$1
  shift
  stack=(docker compose -p "$project" -f docker-compose.local.yml "$@")
  "${stack[@]}" up -d --no-build rj-metabase
  wait_for_app
}

start_warehouse() {
  export POSTGRES_PASSWORD
  POSTGRES_PASSWORD=$(openssl rand -hex 24)
  echo "::add-mask::$POSTGRES_PASSWORD"
  warehouse=$(docker run -d --rm --name warehouse --network "$1_default" \
    -e POSTGRES_PASSWORD -e POSTGRES_DB=customer postgres:16-alpine)
  for _ in {1..45}; do
    if docker exec "$warehouse" pg_isready -h 127.0.0.1 -U postgres; then return 0; fi
    sleep 2
  done
  echo "Disposable PostgreSQL warehouse did not start." >&2
  return 1
}

finish_stack() {
  if [[ -n ${warehouse:-} ]]; then
    docker stop "$warehouse"
    unset warehouse
  fi
  "${stack[@]}" down --volumes --remove-orphans
}

echo "::group::Production image and role checks"
bash "$here/build-image.sh" --target build -t rj-quality:build
bash "$here/application-lint.sh" "${BASE_SHA:?Missing base commit}"
bash "$here/build-image.sh" -t rj-metabase:local
python3 -m pip install --only-binary=:all: -r services/bi-as-code/requirements.txt
start_stack quality-core
start_warehouse quality-core
# A contract failure is still fatal. Tear down its stack and gather the
# independent feature results before returning the failure to the gate.
smoke_exit=0
RJ_BI_SOURCE_PASSWORD="$POSTGRES_PASSWORD" bash services/bi-as-code/with-postgres.sh \
  python3 -B "$here/smoke.py" || smoke_exit=$?
finish_stack
if (( smoke_exit == 0 )); then complete_suite app; fi
echo "::endgroup::"

# Reuse the production build stage. These test trees are excluded by .dockerignore.
backend_tests() {
  docker run --rm --entrypoint bash \
    -v "$PWD/test:/app/test:ro" -v "$PWD/test_config:/app/test_config:ro" \
    -v "$PWD/test_modules:/app/test_modules:ro" -v "$PWD/test_resources:/app/test_resources:ro" \
    rj-quality:build ./bin/test-agent --oss :only "$2" | python3 -B "$here/checks.py" clojure "$1"
}
frontend_tests() {
  local scope=$1
  shift
  docker run --rm rj-quality:build bun run test-unit-agent --runInBand "$@" 2>&1 |
    python3 -B "$here/checks.py" jest "$scope"
}

# The planner returns validated file names and namespace symbols. Never source a PR-provided list.
extra=$(mktemp)
python3 -B - "$BASE_SHA" > "$extra" <<'PYTHON'
import sys
sys.path.insert(0, ".github/scripts/rj_quality")
from plan import files, native_tests
for kind, target in native_tests(files("diff", "--no-renames", "--diff-filter=ACMT", "--name-only", sys.argv[1], "HEAD")):
    print(kind, target)
PYTHON
jest=()
while read -r kind target; do
  case "$kind" in
    jest) jest+=("$target") ;;
    clojure) backend_tests 1 "[$target]" ;;
    *) echo "Unexpected native test plan" >&2; exit 1 ;;
  esac
done < "$extra"
rm -f "$extra"
if (( ${#jest[@]} )); then
  frontend_tests "${#jest[@]}" --runTestsByPath "${jest[@]}"
fi
complete_suite native

if includes branding || includes packs || includes alerts; then
  docker run --rm rj-quality:build bun run type-check
fi
if includes branding; then
  echo "::group::Branding and HTTPS"
  bash bin/verify-rj-branding
  frontend_tests branding ClientBrandingSettingsPage.unit.spec read-brand-logo.unit.spec \
    use-help-link.unit.spec SiteUrlWidget.unit.spec selectors/selectors.unit.spec \
    Onboarding/tests/common.unit.spec ParameterLinkedFilters.unit.spec
  backend_tests branding '[metabase.appearance.settings-test
    metabase.channel.template.handlebars-test/setup-invitation-links-test]'
  complete_suite branding
  echo "::endgroup::"
fi
if includes packs; then
  echo "::group::Dashboard packs"
  frontend_tests packs AutomaticDashboardApp.unit.spec.tsx
  backend_tests packs '[metabase.xrays.api.automagic-dashboards-test/dashboard-packs-test
    metabase.xrays.api.automagic-dashboards-test/dashboard-pack-permissions-test
    metabase.xrays.api.automagic-dashboards-test/unavailable-dashboard-pack-test
    metabase.xrays.automagic-dashboards.core-test/related-card-generation-test]'
  complete_suite packs
  echo "::endgroup::"
fi
if includes alerts; then
  echo "::group::Alert configuration, evaluation and delivery"
  frontend_tests alerts --runTestsByPath frontend/src/metabase/notifications/period-change.unit.spec.ts \
    frontend/src/metabase/notifications/modals/CreateOrEditQuestionAlertModal/CreateOrEditQuestionAlertModal.unit.spec.tsx
  backend_tests alerts '[metabase.app-db.schema-migrations-test/percentage-alert-rollback-test
    metabase.notification.api.notification-test/period-change-configuration-test
    metabase.notification.payload.impl.card-test/period-change-eligibility-test
    metabase.notification.payload.impl.card-test/period-change-email-test
    metabase.notification.payload.impl.card-test/send-condition-dynamic-goal-test]'
  complete_suite alerts
  echo "::endgroup::"
fi
if includes workspaces; then
  echo "::group::Workspace isolation, HTTPS and PostgreSQL recovery"
  bash deploy/workspaces/smoke.sh
  complete_suite workspaces
  echo "::endgroup::"
fi
if includes billing; then
  echo "::group::Quotas, committed rows, upgrade, races and service outages"
  export RJ_WORKSPACE_ID=smoke RJ_WORKSPACE_OWNER=billing@example.org RJ_BILLING_KEY
  RJ_BILLING_KEY=$(openssl rand -hex 32)
  echo "::add-mask::$RJ_BILLING_KEY"
  docker compose -p billing-test -f docker-compose.local.yml -f docker-compose.billing.yml build rj-billing
  start_stack billing-test -f docker-compose.billing.yml
  start_warehouse billing-test
  # Import runs the H2 test. The feature workflow alone invokes the PostgreSQL
  # follow-up automatically, so request that exercise explicitly in this job.
  PYTHONPATH=services/rj-billing python3 -B -c 'from live import request
from postgres_live import verify_postgres
verify_postgres(request)'
  finish_stack
  complete_suite billing
  echo "::endgroup::"
fi
if includes ask; then
  echo "::group::Ask AI on real permissions and billing"
  export RJ_WORKSPACE_ID=ask-test RJ_WORKSPACE_OWNER=admin@example.org
  docker compose -p ask-test -f docker-compose.local.yml -f docker-compose.billing.yml build rj-billing
  start_stack ask-test -f docker-compose.billing.yml
  python3 -B "$here/checks.py" node services/ask-ai/live.mjs
  finish_stack
  complete_suite ask
  echo "::endgroup::"
fi
if includes portals; then
  echo "::group::Two-client portal preview in Chrome"
  export MB_EMBEDDING_SECRET_KEY RJ_PORTAL_CONFIG="$PWD/deploy/client-portals/portals.example.json"
  export RJ_PORTAL_ORIGIN=http://127.0.0.1:8090 RJ_METABASE_ORIGIN=http://127.0.0.1:8080
  MB_EMBEDDING_SECRET_KEY=$(openssl rand -hex 32)
  echo "::add-mask::$MB_EMBEDDING_SECRET_KEY"
  docker compose -f docker-compose.local.yml -f docker-compose.portals.yml config --quiet
  docker compose -f docker-compose.local.yml -f docker-compose.portals.yml build client-portals
  start_stack rj-metabase -f docker-compose.portals.yml
  python3 -B deploy/client-portals/test/live_metabase.py
  finish_stack
  complete_suite portals
  echo "::endgroup::"
fi
if includes sync; then
  echo "::group::File uploads, permission checks and atomic refresh"
  backend_tests sync '[metabase.upload.parsing-test]'
  export SYNC_ENV=/dev/null
  docker compose -p sync-test -f docker-compose.local.yml -f docker-compose.data-sync.yml build data-sync
  start_stack sync-test -f docker-compose.data-sync.yml
  start_warehouse sync-test
  python3 -B -u services/data-sync/live.py
  finish_stack
  complete_suite sync
  echo "::endgroup::"
fi
if includes connectors; then
  echo "::group::Four provider fixtures through Chrome, Metabase and PostgreSQL"
  start_stack connector-test
  start_warehouse connector-test
  python3 -B -u services/data-sync/test_business_live.py
  finish_stack
  complete_suite connectors
  echo "::endgroup::"
fi

exit "$smoke_exit"
