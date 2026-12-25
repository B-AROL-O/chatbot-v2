{{/* Chart name, truncated to the 63 characters a DNS label allows. */}}
{{- define "chatbotv2.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Release-qualified name, the prefix of every object. */}}
{{- define "chatbotv2.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "chatbotv2.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "chatbotv2.labels" -}}
helm.sh/chart: {{ include "chatbotv2.chart" . }}
{{ include "chatbotv2.selectorLabels" . }}
app.kubernetes.io/version: {{ include "chatbotv2.imageTag" . | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "chatbotv2.selectorLabels" -}}
app.kubernetes.io/name: {{ include "chatbotv2.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "chatbotv2.imageTag" -}}
{{- .Values.image.tag | default .Chart.AppVersion }}
{{- end }}

{{- define "chatbotv2.image" -}}
{{- printf "%s:%s" .Values.image.repository (include "chatbotv2.imageTag" .) }}
{{- end }}

{{- define "chatbotv2.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "chatbotv2.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/* Name of the Secret the backend reads: the operator's, or the chart's. */}}
{{- define "chatbotv2.secretName" -}}
{{- .Values.existingSecret | default (printf "%s-secrets" (include "chatbotv2.fullname" .)) }}
{{- end }}

{{/* gradio.auth is read as `(.Values.gradio.auth | default dict)` in every template: values kept from
     a chart older than 0.5.0 by `helm upgrade --reuse-values` don't have it. */}}

{{/* Name of the Secret holding the frontend's login password: the operator's, or the chart's.
     Only the Gradio container reads it, never the backend. */}}
{{- define "chatbotv2.gradioAuthSecretName" -}}
{{- (.Values.gradio.auth | default dict).existingSecret | default (printf "%s-gradio-auth" (include "chatbotv2.fullname" .)) }}
{{- end }}

{{/* True when there is a Secret to mount at all. */}}
{{- define "chatbotv2.hasSecret" -}}
{{- if or .Values.existingSecret .Values.secrets }}true{{ end }}
{{- end }}

{{- define "chatbotv2.claimName" -}}
{{- .Values.persistence.existingClaim | default (printf "%s-data" (include "chatbotv2.fullname" .)) }}
{{- end }}

{{/* The settings that may only come from a Secret. */}}
{{- define "chatbotv2.secretKeys" -}}
LLM_API_TOKEN DOCSVC_READ_CLIENT_SECRET S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY HF_TOKEN OTEL_EXPORTER_OTLP_HEADERS OTEL_EXPORTER_OTLP_METRICS_HEADERS OTEL_EXPORTER_OTLP_LOGS_HEADERS
{{- end }}

{{/* Where the documents-domain prompt is mounted. */}}
{{- define "chatbotv2.promptPath" -}}
/etc/chatbotv2/prompt/documents.txt
{{- end }}

{{/*
Checks that fail the render with a message naming the value to fix.
Included once, from the ConfigMap template.
*/}}
{{- define "chatbotv2.validate" -}}
{{- if not .Values.llm.baseUrl }}
{{- fail "llm.baseUrl is required: the OpenAI-compatible endpoint (LLM_BASE_URL)" }}
{{- end }}
{{- if not .Values.llm.model }}
{{- fail "llm.model is required: the model served at llm.baseUrl (LLM_MODEL)" }}
{{- end }}
{{- if and .Values.existingSecret .Values.secrets }}
{{- fail "set either existingSecret or secrets, not both: the backend reads one Secret" }}
{{- end }}
{{- $secretKeys := splitList " " (include "chatbotv2.secretKeys" .) }}
{{- range $key, $_ := .Values.config }}
{{- if has $key $secretKeys }}
{{- fail (printf "config.%s is a secret: move it to secrets (or to existingSecret)" $key) }}
{{- end }}
{{- if has $key (list "LLM_BASE_URL" "LLM_MODEL") }}
{{- fail (printf "config.%s: set it with llm.baseUrl / llm.model instead" $key) }}
{{- end }}
{{- end }}
{{- range $key, $_ := .Values.gradio.config }}
{{- if has $key $secretKeys }}
{{- fail (printf "gradio.config.%s is a secret, and the frontend does not need it" $key) }}
{{- end }}
{{- if has $key (list "CHATBOT_API_URL" "CHATBOT_SHARE" "GRADIO_SERVER_NAME" "GRADIO_SERVER_PORT") }}
{{- fail (printf "gradio.config.%s is set by the chart" $key) }}
{{- end }}
{{- end }}
{{- range $key := list "GRADIO_AUTH_USERNAME" "GRADIO_AUTH_PASSWORD" }}
{{- if or (hasKey $.Values.config $key) (hasKey $.Values.gradio.config $key) (hasKey $.Values.secrets $key) }}
{{- fail (printf "%s: set the frontend's login with gradio.auth, which keeps the password in a Secret only the frontend reads" $key) }}
{{- end }}
{{- end }}
{{- with .Values.gradio.auth }}
{{- if and .password .existingSecret }}
{{- fail "set either gradio.auth.password or gradio.auth.existingSecret, not both" }}
{{- end }}
{{- if and .username (not (or .password .existingSecret)) }}
{{- fail "gradio.auth.username needs a password: set gradio.auth.password, or gradio.auth.existingSecret naming a Secret with the key GRADIO_AUTH_PASSWORD" }}
{{- end }}
{{- if and (not .username) (or .password .existingSecret) }}
{{- fail "gradio.auth.password / gradio.auth.existingSecret need gradio.auth.username" }}
{{- end }}
{{- if and .username $.Values.gradio.enabled }}
{{- if gt (int $.Values.gradio.replicaCount) 1 }}
{{- fail "gradio.auth needs gradio.replicaCount: 1: each replica keeps its logins in its own memory, so one does not recognize a login made on another" }}
{{- end }}
{{- /* The version a tag starts with, without a suffix such as -rc1. Other tags (latest, a commit) can't be judged. */}}
{{- $tag := include "chatbotv2.imageTag" $ }}
{{- $version := regexFind "^v?[0-9]+\\.[0-9]+(\\.[0-9]+)?" $tag }}
{{- if and $version (semverCompare "<=2.5.0" $version) }}
{{- fail (printf "gradio.auth needs an image newer than 2.5.0, not %s: older ones ignore the login and serve the page to anyone. Set image.tag" $tag) }}
{{- end }}
{{- end }}
{{- end }}
{{- if and .Values.documentsDomain.systemPrompt (hasKey .Values.config "DOCUMENTS_SYSTEM_PROMPT_FILE") }}
{{- fail "set either documentsDomain.systemPrompt or config.DOCUMENTS_SYSTEM_PROMPT_FILE, not both" }}
{{- end }}
{{- $authMode := .Values.config.AUTH_MODE | default "dev" | toString }}
{{- if and .Values.gradio.enabled (eq $authMode "jwt") }}
{{- fail "gradio.enabled with config.AUTH_MODE=jwt: the Gradio frontend sends no bearer token, so every chat would get a 401. Set gradio.enabled: false and use your own client, or use AUTH_MODE=dev with the frontend kept internal" }}
{{- end }}
{{- $apiServiceType := .Values.api.service.type | default "ClusterIP" }}
{{- if and (ne $apiServiceType "ClusterIP") (ne $authMode "jwt") }}
{{- fail (printf "api.service.type=%s makes the api reachable from outside the cluster, but config.AUTH_MODE is %q: that mode trusts every caller. Set AUTH_MODE=jwt to expose the api, or use ClusterIP" $apiServiceType $authMode) }}
{{- end }}
{{- if gt (int .Values.api.replicaCount) 1 }}
{{- if not .Values.persistence.enabled }}
{{- fail "api.replicaCount > 1 needs persistence.enabled: with an emptyDir each replica would have its own, empty, data" }}
{{- end }}
{{- if not (has "ReadWriteMany" .Values.persistence.accessModes) }}
{{- fail "api.replicaCount > 1 needs persistence.accessModes to include ReadWriteMany: every replica mounts the same stores" }}
{{- end }}
{{- end }}
{{- if .Values.ingress.enabled }}
{{- range .Values.ingress.hosts }}
{{- range .paths }}
{{- if not (has .backend (list "gradio" "api")) }}
{{- fail (printf "ingress path %s: backend must be gradio or api, not %q" .path .backend) }}
{{- end }}
{{- if and (eq .backend "api") (ne $authMode "jwt") }}
{{- fail (printf "ingress path %s routes to the api, but config.AUTH_MODE is %q: that mode trusts every caller. Set AUTH_MODE=jwt to expose the api" .path $authMode) }}
{{- end }}
{{- if and (eq .backend "gradio") (not $.Values.gradio.enabled) }}
{{- fail (printf "ingress path %s routes to gradio, but gradio.enabled is false" .path) }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}

{{/* Settings of the backend and of ingestion: one ConfigMap, one Secret. */}}
{{- define "chatbotv2.backendEnvFrom" -}}
- configMapRef:
    name: {{ include "chatbotv2.fullname" . }}-config
{{- if include "chatbotv2.hasSecret" . }}
- secretRef:
    name: {{ include "chatbotv2.secretName" . }}
{{- end }}
{{- end }}

{{/* Volumes of the backend and of ingestion. */}}
{{- define "chatbotv2.backendVolumes" -}}
- name: data
{{- if .Values.persistence.enabled }}
  persistentVolumeClaim:
    claimName: {{ include "chatbotv2.claimName" . }}
{{- else }}
  emptyDir: {}
{{- end }}
- name: tmp
  emptyDir: {}
{{- if .Values.documentsDomain.systemPrompt }}
- name: prompt
  configMap:
    name: {{ include "chatbotv2.fullname" . }}-prompt
{{- end }}
{{- end }}

{{- define "chatbotv2.backendVolumeMounts" -}}
- name: data
  mountPath: /app/data
- name: tmp
  mountPath: /tmp
{{- if .Values.documentsDomain.systemPrompt }}
- name: prompt
  mountPath: {{ include "chatbotv2.promptPath" . | dir }}
  readOnly: true
{{- end }}
{{- end }}

{{/* Restart pods when their settings change. */}}
{{- define "chatbotv2.configChecksums" -}}
checksum/config: {{ include (print $.Template.BasePath "/configmap.yaml") . | sha256sum }}
{{- if .Values.secrets }}
checksum/secret: {{ include (print $.Template.BasePath "/secret.yaml") . | sha256sum }}
{{- end }}
{{- end }}
