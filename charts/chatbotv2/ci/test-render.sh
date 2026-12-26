#!/usr/bin/env bash
# Render-time checks of the chatbotv2 chart: what kubeconform cannot see.
# Invalid values must fail the render with a message naming the value to fix,
# and the rendered objects must keep the chart's promises (secrets only in
# Secrets, no secrets in the frontend, the update strategy the volume needs).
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

echo "== invalid values fail the render"
expect_error "no values" "llm.baseUrl is required"
expect_error "no model" "llm.model is required" --set llm.baseUrl=http://x
expect_error "existingSecret and secrets" "either existingSecret or secrets" \
  -f "$MIN" --set existingSecret=mine --set secrets.LLM_API_TOKEN=t
expect_error "secret in config" "config.LLM_API_TOKEN is a secret" \
  -f "$MIN" --set config.LLM_API_TOKEN=t
expect_error "LLM_MODEL in config" "set it with llm.baseUrl / llm.model" \
  -f "$MIN" --set config.LLM_MODEL=m
expect_error "OTLP credentials in config" "config.OTEL_EXPORTER_OTLP_HEADERS is a secret" \
  -f "$MIN" --set config.OTEL_EXPORTER_OTLP_HEADERS=Authorization=x
expect_error "secret in gradio.config" "gradio.config.HF_TOKEN is a secret" \
  -f "$MIN" --set gradio.config.HF_TOKEN=t
expect_error "CHATBOT_SHARE in gradio.config" "gradio.config.CHATBOT_SHARE is set by the chart" \
  -f "$MIN" --set gradio.config.CHATBOT_SHARE=true
expect_error "prompt twice" "documentsDomain.systemPrompt or config.DOCUMENTS_SYSTEM_PROMPT_FILE" \
  -f "$MIN" --set documentsDomain.systemPrompt=p --set config.DOCUMENTS_SYSTEM_PROMPT_FILE=/p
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
expect_match "image tag defaults to appVersion $app_version" \
  "image: \"ghcr.io/b-arol-o/chatbotv2:$app_version\"" "$out"
expect_match "ReadWriteOnce volume: Recreate strategy" "type: Recreate" "$out"
expect_match "claim kept on uninstall" "helm.sh/resource-policy: keep" "$out"
expect_no_match "no Secret without secrets" "^kind: Secret$" "$out"
expect_no_match "no secretRef without secrets" "secretRef:" "$out"
expect_match "data volume at /app/data" "mountPath: /app/data" "$out"
expect_match "runs as uid 1000" "runAsUser: 1000" "$out"
expect_match "frontend never shares publicly" 'name: CHATBOT_SHARE[[:space:]]+value: "false"' \
  "$(tr '\n' ' ' <<<"$out")"
expect_no_match "no ingestion CronJob by default" "^kind: CronJob$" "$out"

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

echo "== api only, AUTH_MODE=jwt"
out="$(render -f "$CHART/ci/api-only-values.yaml")"
expect_no_match "no frontend" "app.kubernetes.io/component: gradio" "$out"
expect_match "ingress routes to the api" "name: t-chatbotv2-api" "$out"
notes="$(helm install t "$CHART" --dry-run=client -f "$FULL" 2>&1)"
expect_match "install notes warn about the unauthenticated frontend" "has no login" "$notes"
notes="$(helm install t "$CHART" --dry-run=client -f "$CHART/ci/api-only-values.yaml" 2>&1)"
expect_no_match "no such warning without a frontend" "has no login" "$notes"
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

echo "== persistence disabled"
out="$(render -f "$MIN" --set persistence.enabled=false)"
expect_no_match "no claim" "^kind: PersistentVolumeClaim$" "$out"
expect_no_match "rolling update" "type: Recreate" "$out"

if ((failures > 0)); then
  echo "$failures check(s) failed"
  exit 1
fi
echo "all checks passed"
