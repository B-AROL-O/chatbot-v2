#!/usr/bin/env bash
# Render-time checks of the chatbotv2 chart: what kubeconform cannot see.
# Invalid values must fail the render with a message naming the value to fix,
# and the rendered objects must keep the chart's promises (secrets only in
# Secrets, no backend secrets in the frontend, the update strategy the volume needs).
#
# Usage: charts/chatbotv2/ci/test-render.sh   (needs helm on PATH)
set -euo pipefail

CHART="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MIN="$CHART/ci/minimal-values.yaml"
FULL="$CHART/ci/full-values.yaml"
failures=0

render() { helm template t "$CHART" "$@" 2>&1; }

pass() { printf 'ok   %s\n' "$1"; }
fail() {
  printf 'FAIL %s\n' "$1"
  failures=$((failures + 1))
}

# expect_error <description> <message fragment> <helm args...>
expect_error() {
  local what="$1" want="$2" out
  shift 2
  if out="$(render "$@")"; then
    fail "$what: rendered, expected an error"
  elif grep -qF -- "$want" <<<"$out"; then
    pass "$what"
  else
    fail "$what: wrong error: $(tail -n 1 <<<"$out")"
  fi
}

# expect_match <description> <grep -E pattern> <rendered text>
expect_match() {
  if grep -qE -- "$2" <<<"$3"; then pass "$1"; else fail "$1"; fi
}
expect_no_match() {
  if grep -qE -- "$2" <<<"$3"; then fail "$1"; else pass "$1"; fi
}

# expect_images <description> <every image, sorted, space-separated> <rendered text>
expect_images() {
  local got
  got="$(sed -nE 's/^ +image: "(.*)"$/\1/p' <<<"$3" | LC_ALL=C sort -u | paste -sd' ')"
  if [[ "$got" == "$2" ]]; then pass "$1"; else fail "$1: got $got"; fi
}

echo "== invalid values fail the render"
expect_error "no values" "llm.baseUrl is required"
expect_error "no model" "llm.model is required" --set llm.baseUrl=http://x
expect_error "existingSecret and secrets" "either existingSecret or secrets" \
  -f "$MIN" --set existingSecret=mine --set secrets.LLM_API_TOKEN=t
expect_error "secret in config" "config.LLM_API_TOKEN is a secret" \
  -f "$MIN" --set config.LLM_API_TOKEN=t
expect_error "LLM_MODEL in config" "set it with llm.baseUrl / llm.model" \
  -f "$MIN" --set config.LLM_MODEL=m
expect_error "S3 secret in config" "config.S3_SECRET_ACCESS_KEY is a secret" \
  -f "$MIN" --set config.S3_SECRET_ACCESS_KEY=s
expect_error "OTLP credentials in config" "config.OTEL_EXPORTER_OTLP_HEADERS is a secret" \
  -f "$MIN" --set config.OTEL_EXPORTER_OTLP_HEADERS=Authorization=x
expect_error "secret in gradio.config" "gradio.config.HF_TOKEN is a secret" \
  -f "$MIN" --set gradio.config.HF_TOKEN=t
expect_error "CHATBOT_SHARE in gradio.config" "gradio.config.CHATBOT_SHARE is set by the chart" \
  -f "$MIN" --set gradio.config.CHATBOT_SHARE=true
expect_error "login in gradio.config" "GRADIO_AUTH_PASSWORD: set the frontend's login with gradio.auth" \
  -f "$MIN" --set gradio.config.GRADIO_AUTH_PASSWORD=p
expect_error "login password in the backend's secrets" "GRADIO_AUTH_PASSWORD: set the frontend's login with gradio.auth" \
  -f "$MIN" --set secrets.GRADIO_AUTH_PASSWORD=p
expect_error "login username without a password" "gradio.auth.username needs a password" \
  -f "$MIN" --set gradio.auth.username=u
expect_error "login password without a username" "need gradio.auth.username" \
  -f "$MIN" --set gradio.auth.password=p
expect_error "login password twice" "gradio.auth.password or gradio.auth.existingSecret, not both" \
  -f "$MIN" --set gradio.auth.username=u --set gradio.auth.password=p --set gradio.auth.existingSecret=s
LOGIN=(--set gradio.auth.username=u --set gradio.auth.password=p)
expect_error "login with 2 frontend replicas" "gradio.auth needs gradio.replicaCount: 1" \
  -f "$MIN" "${LOGIN[@]}" --set gradio.replicaCount=2
for tag in 2.6.0 v2.4.0 2.5 2.6.0-rc1; do
  expect_error "release $tag, which has no frontend image" "chatbotv2-gradio:$tag does not exist" \
    -f "$MIN" --set-string image.tag="$tag"
done
expect_error "gradio.image.tag from a release without that image" "chatbotv2-gradio:2.6.0 does not exist" \
  -f "$MIN" --set gradio.image.tag=2.6.0
expect_error "release 2.6.0, which has no ingestion image" "chatbotv2-ingest:2.6.0 does not exist" \
  -f "$MIN" --set gradio.enabled=false --set ingestion.enabled=true --set image.tag=2.6.0
expect_error "prompt twice" "documentsDomain.systemPrompt or config.DOCUMENTS_SYSTEM_PROMPT_FILE" \
  -f "$MIN" --set documentsDomain.systemPrompt=p --set config.DOCUMENTS_SYSTEM_PROMPT_FILE=/p
expect_error "access map twice" "accessMap or config.ACCESS_MAP_FILE" \
  -f "$MIN" --set accessMap.roles.R.unrestricted=true --set config.ACCESS_MAP_FILE=/a
expect_error "access map without roles" "accessMap needs roles" -f "$MIN" --set accessMap.other=1
expect_error "2 replicas on ReadWriteOnce" "needs persistence.accessModes to include ReadWriteMany" \
  -f "$MIN" --set api.replicaCount=2
expect_error "2 replicas without persistence" "needs persistence.enabled" \
  -f "$MIN" --set api.replicaCount=2 --set persistence.enabled=false
expect_error "unknown ingress backend" 'backend must be gradio or api, not "web"' \
  -f "$MIN" --set ingress.enabled=true --set 'ingress.hosts[0].host=h' \
  --set 'ingress.hosts[0].paths[0].path=/' --set 'ingress.hosts[0].paths[0].backend=web'
expect_error "ingress to a disabled gradio" "gradio.enabled is false" \
  -f "$MIN" --set gradio.enabled=false --set ingress.enabled=true
expect_error "gradio with AUTH_MODE=jwt" "the Gradio frontend sends no bearer token" \
  -f "$MIN" --set config.AUTH_MODE=jwt
expect_error "ingress to the api in dev mode (default)" 'routes to the api, but config.AUTH_MODE is "dev"' \
  -f "$MIN" --set ingress.enabled=true --set 'ingress.hosts[0].host=h' \
  --set 'ingress.hosts[0].paths[0].path=/' --set 'ingress.hosts[0].paths[0].backend=api'
for type in LoadBalancer NodePort; do
  expect_error "api Service of type $type in dev mode (default)" \
    "api.service.type=$type makes the api reachable" \
    -f "$MIN" --set api.service.type="$type"
done

API="$CHART/ci/api-only-values.yaml"
expect_error "MCP in jwt mode without MCP_RESOURCE_URL" "needs config.MCP_RESOURCE_URL" \
  -f "$API" --set config.MCP_ENABLED=true --set config.MCP_ALLOWED_HOSTS=api.chatbot.example.com
expect_error "MCP behind an ingress host missing from MCP_ALLOWED_HOSTS" \
  "config.MCP_ALLOWED_HOSTS does not list it" \
  -f "$API" --set config.MCP_ENABLED=true \
  --set config.MCP_RESOURCE_URL=https://api.chatbot.example.com/mcp

echo "== defaults (minimal values)"
out="$(render -f "$MIN")"
app_version="$(sed -n 's/^appVersion: *"\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$CHART/Chart.yaml")"
expect_images "default images, tagged with appVersion $app_version" \
  "ghcr.io/b-arol-o/chatbotv2-gradio:$app_version ghcr.io/b-arol-o/chatbotv2:$app_version" "$out"
expect_match "ReadWriteOnce volume: Recreate strategy" "type: Recreate" "$out"
expect_match "claim kept on uninstall" "helm.sh/resource-policy: keep" "$out"
expect_no_match "no Secret without secrets" "^kind: Secret$" "$out"
expect_no_match "no secretRef without secrets" "secretRef:" "$out"
expect_match "data volume at /app/data" "mountPath: /app/data" "$out"
expect_match "runs as uid 1000" "runAsUser: 1000" "$out"
expect_match "frontend never shares publicly" 'name: CHATBOT_SHARE[[:space:]]+value: "false"' \
  "$(tr '\n' ' ' <<<"$out")"
expect_no_match "no ingestion CronJob by default" "^kind: CronJob$" "$out"

echo "== one image per role"
ALL=(-f "$MIN" --set ingestion.enabled=true)
THREE="ghcr.io/b-arol-o/chatbotv2-gradio:9.0.0 ghcr.io/b-arol-o/chatbotv2-ingest:9.0.0 ghcr.io/b-arol-o/chatbotv2:9.0.0"
expect_images "image.tag sets the version of the three images" \
  "$THREE" \
  "$(render "${ALL[@]}" --set image.tag=9.0.0)"
expect_images "each image can be replaced" "r/a:1 r/g:2 r/i:3" \
  "$(render "${ALL[@]}" --set image.repository=r/a --set-string image.tag=1 \
    --set gradio.image.repository=r/g --set-string gradio.image.tag=2 \
    --set ingestion.image.repository=r/i --set-string ingestion.image.tag=3)"
for part in api-deployment:chatbotv2 gradio-deployment:chatbotv2-gradio ingestion-cronjob:chatbotv2-ingest; do
  expect_images "${part%:*} runs ${part#*:}" "ghcr.io/b-arol-o/${part#*:}:9.0.0" \
    "$(render "${ALL[@]}" --set image.tag=9.0.0 --show-only "templates/${part%:*}.yaml")"
done
# What `helm upgrade --reuse-values` leaves from a chart older than 0.6.0.
expect_images "renders without gradio.image and ingestion.image in the values" \
  "$THREE" \
  "$(render "${ALL[@]}" --set image.tag=9.0.0 --set gradio.image=null --set ingestion.image=null)"

echo "== full values"
out="$(render -f "$FULL")"
configmaps="$(helm template t "$CHART" -f "$FULL" --show-only templates/configmap.yaml)"
expect_no_match "no secret value in a ConfigMap" "test-token|test-secret|test-otlp" "$configmaps"
expect_match "numbers and booleans in config become strings" \
  'CHAT_TOOL_CONCURRENCY: "4"' "$configmaps"
gradio="$(helm template t "$CHART" -f "$FULL" --show-only templates/gradio-deployment.yaml)"
expect_no_match "frontend gets no Secret" "secretRef|secretKeyRef" "$gradio"
expect_no_match "frontend gets no backend settings" "configMapRef|LLM_" "$gradio"
expect_match "frontend reaches the API Service" 'value: "http://t-chatbotv2-api:8000"' "$gradio"
expect_match "frontend gets ENABLED_DOMAINS from config" 'name: ENABLED_DOMAINS' "$gradio"
expect_match "frontend gets DOCUMENTS_DOMAIN_KEY from config" 'name: DOCUMENTS_DOMAIN_KEY' "$gradio"
override="$(helm template t "$CHART" -f "$FULL" --set gradio.config.ENABLED_DOMAINS=sample_cdo \
  --show-only templates/gradio-deployment.yaml)"
expect_match "gradio.config overrides ENABLED_DOMAINS" 'value: "sample_cdo"' "$override"
if [[ "$(grep -c 'name: ENABLED_DOMAINS' <<<"$override")" == 1 ]]; then
  pass "ENABLED_DOMAINS set once when overridden"
else
  fail "ENABLED_DOMAINS set once when overridden"
fi
api="$(helm template t "$CHART" -f "$FULL" --show-only templates/api-deployment.yaml)"
expect_no_match "ReadWriteMany volume: rolling update" "type: Recreate" "$api"
expect_match "extra volume mounted in the backend" "mountPath: /etc/otlp-tls" "$api"
expect_match "prompt file points at the mounted prompt" \
  'DOCUMENTS_SYSTEM_PROMPT_FILE: "/etc/chatbotv2/prompt/documents.txt"' "$configmaps"
expect_match "ingestion is a suspended CronJob" "suspend: true" "$out"
expect_match "ingestion runs sme-ingest-docsvc by default" 'sme-ingest-docsvc' "$out"
s3="$(render -f "$FULL" --set 'ingestion.command[0]=sme-ingest-s3' --show-only templates/ingestion-cronjob.yaml)"
expect_match "ingestion command is configurable" '^ +- sme-ingest-s3$' "$s3"
expect_no_match "only the chosen ingestor runs" 'sme-ingest-docsvc' "$s3"
# blank <rendered text>: the variables set to "", which hide the Secret's
blank() { tr '\n' ' ' <<<"$1" | grep -oE 'name: [A-Z0-9_]+ +value: ""' | awk '{print $2}' | LC_ALL=C sort | paste -sd' '; }
INGEST_KEYS="DOCSVC_READ_CLIENT_SECRET S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY"
job="$(helm template t "$CHART" -f "$FULL" --show-only templates/ingestion-cronjob.yaml)"
own="$(render -f "$MIN" --set existingSecret=mine --show-only templates/api-deployment.yaml)"
for case in "the chart's Secret:$api" "existingSecret:$own"; do
  if [[ "$(blank "${case#*:}")" == "$INGEST_KEYS" ]]; then
    pass "backend gets no ingestion credentials from ${case%%:*}"
  else
    fail "backend gets no ingestion credentials from ${case%%:*}: blank are $(blank "${case#*:}")"
  fi
done
expect_match "ingestion gets no LLM token" 'LLM_API_TOKEN' "$(blank "$job")"
expect_no_match "ingestion keeps its own credentials" 'DOCSVC|S3_' "$(blank "$job")"

echo "== api only, AUTH_MODE=jwt"
out="$(render -f "$CHART/ci/api-only-values.yaml")"
expect_no_match "no frontend" "app.kubernetes.io/component: gradio" "$out"
expect_match "ingress routes to the api" "name: t-chatbotv2-api" "$out"
out="$(render -f "$CHART/ci/api-only-values.yaml" --set api.service.type=LoadBalancer --show-only templates/api-service.yaml)"
expect_match "with jwt the api Service may be a LoadBalancer" "type: LoadBalancer" "$out"
notes="$(helm install t "$CHART" --dry-run=client -f "$FULL" 2>&1)"
expect_match "install notes warn about the unauthenticated frontend" "has no login" "$notes"
notes="$(helm install t "$CHART" --dry-run=client -f "$CHART/ci/api-only-values.yaml" 2>&1)"
expect_no_match "no such warning without a frontend" "has no login" "$notes"
notes="$(helm install t "$CHART" --dry-run=client -f "$MIN" 2>&1)"
expect_no_match "no such warning for a ClusterIP frontend" "has no login" "$notes"
notes="$(helm install t "$CHART" --dry-run=client -f "$MIN" --set gradio.service.type=NodePort 2>&1)"
expect_match "install notes warn about a NodePort frontend" "gradio.service.type is NodePort" "$notes"
liveness="$(helm template t "$CHART" -f "$MIN" --show-only templates/api-deployment.yaml | grep -A6 'livenessProbe:')"
expect_match "liveness tolerates a busy backend" "failureThreshold: 10" "$liveness"

echo "== existingSecret"
out="$(render -f "$MIN" --set existingSecret=my-secrets)"
expect_no_match "no Secret rendered" "^kind: Secret$" "$out"
expect_match "backend reads the named Secret" "name: my-secrets" "$out"

echo "== MCP endpoint behind the api ingress"
mcp="$(helm template t "$CHART" -f "$API" --set config.MCP_ENABLED=true \
  --set config.MCP_RESOURCE_URL=https://api.chatbot.example.com/mcp \
  --set config.MCP_ALLOWED_HOSTS=api.chatbot.example.com --show-only templates/configmap.yaml)"
expect_match "MCP settings reach the backend" 'MCP_ALLOWED_HOSTS: "api.chatbot.example.com"' "$mcp"
port_wildcard="$(render -f "$API" --set config.MCP_ENABLED=true \
  --set config.MCP_RESOURCE_URL=https://api.chatbot.example.com/mcp \
  --set 'config.MCP_ALLOWED_HOSTS=other.example.com\, api.chatbot.example.com:*')"
expect_match "a host:* entry in MCP_ALLOWED_HOSTS covers the ingress host" "^kind: Ingress$" "$port_wildcard"
expect_match "MCP off: no MCP check on the ingress" "^kind: Ingress$" "$(render -f "$API")"

echo "== access map"
access="$(helm template t "$CHART" -f "$API" --set accessMap.roles.Chatbot\\.Staff.unrestricted=true \
  --set 'accessMap.roles.Chatbot\.Acme.customers={acme}' --show-only templates/configmap.yaml)"
expect_match "backend points at the mounted access map" \
  'ACCESS_MAP_FILE: "/etc/chatbotv2/access-map/access-map.yaml"' "$access"
expect_match "access map holds the roles" 'Chatbot.Acme:' "$access"
expect_match "access map keeps each grant" '- acme' "$access"
api_access="$(helm template t "$CHART" -f "$API" --set accessMap.roles.R.unrestricted=true \
  --show-only templates/api-deployment.yaml)"
expect_match "access map mounted read-only in the backend" \
  'mountPath: /etc/chatbotv2/access-map' "$api_access"
expect_no_match "no access map, no mount" "access-map" \
  "$(helm template t "$CHART" -f "$API" --show-only templates/api-deployment.yaml)"
jwt_notes="$(helm install t "$CHART" --dry-run=client -f "$API" 2>&1)"
expect_match "notes warn about jwt without an access map" "without an access map" "$jwt_notes"
expect_no_match "no warning with an access map" "without an access map" \
  "$(helm install t "$CHART" --dry-run=client -f "$API" --set accessMap.roles.R.unrestricted=true 2>&1)"

echo "== gradio login"
health="$(helm template t "$CHART" -f "$MIN" --show-only templates/gradio-deployment.yaml)"
expect_no_match "probes skip /config, which answers 401 with a login" "path: /config" "$health"
expect_match "probes check /" "path: /$" "$health"
expect_no_match "helm test skips /config" '"/config"' \
  "$(helm template t "$CHART" -f "$MIN" --show-only templates/tests/test-health.yaml)"
out="$(render -f "$MIN" --set gradio.auth.username=u --set gradio.auth.password=pw-test)"
gradio="$(helm template t "$CHART" -f "$MIN" --set gradio.auth.username=u --set gradio.auth.password=pw-test \
  --show-only templates/gradio-deployment.yaml)"
api="$(helm template t "$CHART" -f "$MIN" --set gradio.auth.username=u --set gradio.auth.password=pw-test \
  --show-only templates/api-deployment.yaml)"
expect_match "password in the frontend's own Secret" "name: t-chatbotv2-gradio-auth" "$out"
expect_match "frontend reads the password from the Secret" \
  'name: GRADIO_AUTH_PASSWORD[[:space:]]+valueFrom:[[:space:]]+secretKeyRef:[[:space:]]+name: t-chatbotv2-gradio-auth' \
  "$(tr '\n' ' ' <<<"$gradio")"
expect_no_match "password never a plain env value" "pw-test" "$gradio"
expect_match "frontend restarts when the password changes" "checksum/gradio-auth:" "$gradio"
expect_no_match "backend never gets the frontend's password" "gradio-auth|GRADIO_AUTH" "$api"
out="$(render -f "$MIN" --set gradio.auth.username=u --set gradio.auth.existingSecret=my-login)"
expect_no_match "no chart Secret with existingSecret" "^kind: Secret$" "$out"
expect_match "frontend reads the named Secret" "name: my-login" "$out"
notes="$(helm install t "$CHART" --dry-run=client -f "$FULL" --set gradio.auth.username=u \
  --set gradio.auth.password=p 2>&1)"
expect_no_match "no 'no login' warning with a login" "has no login" "$notes"
expect_match "notes say the login is a shared gate" "shared by" "$notes"

for tag in 2.6.1 2.7.0-rc.1 latest; do
  expect_match "release $tag accepted, with a login" "name: GRADIO_AUTH_USERNAME" \
    "$(render -f "$MIN" "${LOGIN[@]}" --set-string image.tag="$tag")"
done
# What `helm upgrade --reuse-values` leaves from a chart older than 0.5.0.
out="$(helm install t "$CHART" --dry-run=client -f "$FULL" --set gradio.auth=null 2>&1)" || true
expect_match "renders without gradio.auth in the values" "name: t-chatbotv2-gradio$" "$out"
expect_match "and warns that there is no login" "has no login" "$out"

echo "== persistence disabled"
out="$(render -f "$MIN" --set persistence.enabled=false)"
expect_no_match "no claim" "^kind: PersistentVolumeClaim$" "$out"
expect_no_match "rolling update" "type: Recreate" "$out"

if ((failures > 0)); then
  echo "$failures check(s) failed"
  exit 1
fi
echo "all checks passed"
