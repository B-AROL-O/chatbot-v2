# Kubernetes Deployment

How to run the sme-chatbot on a Kubernetes cluster with the Helm chart in
[`charts/chatbotv2/`](../../charts/chatbotv2/). For a single host, Docker
Compose is simpler: see [`docker-deployment.md`](docker-deployment.md).

The chart deploys the released images, one per role, by default those of the
release given by the chart's `appVersion`:

| Role | Image | Values key |
| --- | --- | --- |
| backend | `ghcr.io/b-arol-o/chatbotv2` | `image` |
| frontend | `ghcr.io/b-arol-o/chatbotv2-gradio` | `gradio.image` |
| ingestion | `ghcr.io/b-arol-o/chatbotv2-ingest` | `ingestion.image` |

| Object | What it runs |
| --- | --- |
| Deployment + Service `<release>-chatbotv2-api` (:8000) | `sme-chatbot-api`, the FastAPI backend |
| Deployment + Service `<release>-chatbotv2-gradio` (:7860) | `frontends/gradio_app.py`, the chat UI (optional) |
| PersistentVolumeClaim `<release>-chatbotv2-data` | `/app/data`: the SQLite database and the Chroma stores |
| ConfigMap `<release>-chatbotv2-config` | the backend's settings |
| Secret `<release>-chatbotv2-secrets` | the backend's secret settings, unless you bring your own |
| Secret `<release>-chatbotv2-gradio-auth` | the frontend's login password (`gradio.auth.password`), read by the frontend only; only when set |
| CronJob `<release>-chatbotv2-ingest` | DocumentService ingestion, run on demand (optional) |
| Ingress `<release>-chatbotv2` | optional |

Requirements: Helm 3 or 4, and a cluster that can pull from `ghcr.io`
(the images are public). They are built for `linux/amd64` and
`linux/arm64`.

---

## Install

Write a values file with at least the LLM endpoint and model:

```yaml
# my-values.yaml
llm:
  baseUrl: https://your-llm-endpoint/api/v1
  model: gpt-6-luna
secrets:
  LLM_API_TOKEN: changeme
```

Then, from a checkout of this repository:

```bash
helm install chatbot charts/chatbotv2 -n chatbot --create-namespace \
  -f my-values.yaml --wait
helm test chatbot -n chatbot     # both services answer in-cluster
```

The install notes print the `kubectl port-forward` commands to reach the UI
and the API. A missing or contradictory value stops the install with a message
naming the value to fix (for example
`llm.baseUrl is required: the OpenAI-compatible endpoint (LLM_BASE_URL)`).

To deploy another release, set `image.tag`, which sets the version of the three
images. It must be newer than 2.6.0: up to then one image ran every role, and the
chart refuses those versions. To install one of them, use the chart from its tag,
for example `chatbotv2/v2.6.0`.

To pull from your own registry, set the `repository` of all three images.

---

## Settings

Every setting from [`.env.example`](../../.env.example) has a place in the
values. [`values.yaml`](../../charts/chatbotv2/values.yaml) documents each key.

| Setting | Values key |
| --- | --- |
| `LLM_BASE_URL`, `LLM_MODEL` (required) | `llm.baseUrl`, `llm.model` |
| `LLM_API_TOKEN`, `DOCSVC_READ_CLIENT_SECRET`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `HF_TOKEN`, `OTEL_EXPORTER_OTLP_HEADERS` (and its `_METRICS_` / `_LOGS_` variants) | `secrets`, or a Secret you manage named by `existingSecret` |
| any other backend setting (`AUTH_MODE`, `RETRIEVAL_WARMUP`, `DOCSVC_*`, `LANGFUSE_*`, `OTEL_*`, ...) | `config`, e.g. `config: {AUTH_MODE: jwt}` |
| `DOCUMENTS_SYSTEM_PROMPT_FILE` | `documentsDomain.systemPrompt`: the prompt text itself, mounted as a file |
| `ACCESS_MAP_FILE` | `accessMap`: the app role → document access map itself (`roles:` ...), mounted as a file. In jwt mode without it, every valid token reads the whole library, and the install notes warn. Format: [`api-reference.md`](api-reference.md#document-access-by-app-role) |
| `GRADIO_TITLE`, `GRADIO_USER_ID` | `gradio.title`, `gradio.userId` |
| `GRADIO_AUTH_USERNAME`, `GRADIO_AUTH_PASSWORD` | `gradio.auth.username`, and `gradio.auth.password` or a Secret you manage named by `gradio.auth.existingSecret` (key `GRADIO_AUTH_PASSWORD`). See [Exposing the services](#exposing-the-services) |

The chart keeps secrets in their place. It refuses a secret setting under
`config`. The backend and the ingestion Job read the same Secret, but each gets only
the settings it uses: the DocumentService and S3 credentials are blank in the backend,
and the others are blank in the Job. The Gradio frontend gets only the backend URL and its own settings,
never the backend's settings or secrets, and never `CHATBOT_SHARE=true`. Its
one secret, the `gradio.auth` password, sits in a Secret of its own that the
backend never reads; the chart refuses it under `config`, `gradio.config` and
`secrets`. The
exceptions are `ENABLED_DOMAINS` and `DOCUMENTS_DOMAIN_KEY`: when `config`
sets them, the frontend gets them too, so the domain list it falls back to
while `/health` can't be reached matches what the backend serves. Set
`config.ENABLED_DOMAINS` wherever real users are; `gradio.config` overrides
it for the frontend only. Pods
restart when the chart's ConfigMap or Secret changes.

With `existingSecret`, create the Secret first, holding the keys above that
you use:

```bash
kubectl -n chatbot create secret generic chatbot-secrets \
  --from-literal=LLM_API_TOKEN=... --from-literal=DOCSVC_READ_CLIENT_SECRET=...
```

The chart restarts the pods when its own Secret changes, but it cannot see a
Secret it does not manage. After rotating a key in `existingSecret`, restart
the backend yourself:

```bash
kubectl -n chatbot rollout restart deploy/chatbot-chatbotv2-api
```

### Authentication and the Gradio frontend

`AUTH_MODE` decides who may call the backend, and the frontend only works in
one of the two modes:

| `config.AUTH_MODE` | Backend | Gradio frontend |
| --- | --- | --- |
| `dev` (default) | Trusts every caller; every caller sees every document | Works |
| `jwt` | Requires an Entra ID bearer token | Cannot work: it sends no token, so every chat would get a 401 |

So the chart refuses `gradio.enabled` with `AUTH_MODE=jwt`. Run the frontend
for internal use, in `dev` mode, or turn it off and let your own client call
the API with tokens.

---

## Data and replicas

The backend's stores are files under `/app/data`: the SQLite database and the
Chroma vector stores. Chroma opens them with `PersistentClient`, i.e. on local
disk, in the backend's own process. That decides how the chart deploys it:

- **One backend replica by default**, on a `ReadWriteOnce` claim. Upgrades
  stop the old pod before starting the new one (`Recreate`), because the
  volume attaches to one node at a time. Expect a short interruption on every
  upgrade.
- **More replicas need a `ReadWriteMany` claim** (`persistence.accessModes`),
  so every replica mounts the same stores. The chart refuses
  `api.replicaCount > 1` otherwise. Upgrades then roll. **This setup is not
  tested yet** (CI and the kind checks run one replica). `ReadWriteMany`
  usually means NFS-like storage, where SQLite's file locking (`cdo.db`, the
  keyword index) and Chroma's on-disk store are known to be unreliable. The
  backend only reads them, which should be safe, but try it on your storage
  before relying on it.
- **The claim outlives the release.** `helm uninstall` keeps it
  (`persistence.keepOnUninstall`), and installing again under the same release
  name reuses it. Delete it yourself to drop the data.
- **Bring your own volume** with `persistence.existingClaim`. Declare its
  access modes in `persistence.accessModes` as well.
- `persistence.enabled: false` uses an emptyDir, lost with the pod. It is for
  a first look only.

The pods run as uid/gid 1000 with `fsGroup: 1000`, so the volume is writable
without the `chown` the Docker host needs.

### Populating the stores

A new claim is empty. The backend starts, but the documents domain has
nothing to search, and the backend logs
`Vector store not found at data/chroma_docsvc_db`. Either ingest from DocumentService (next section),
or copy an existing `data/` directory in while the backend is stopped:

```bash
kubectl -n chatbot scale deploy/chatbot-chatbotv2-api --replicas=0
kubectl -n chatbot run copy --image=busybox --restart=Never --overrides='
{"spec": {"securityContext": {"runAsUser": 1000, "fsGroup": 1000},
 "containers": [{"name": "copy", "image": "busybox", "command": ["sleep", "3600"],
  "volumeMounts": [{"name": "data", "mountPath": "/app/data"}]}],
 "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "chatbot-chatbotv2-data"}}]}}'
kubectl -n chatbot wait --for=condition=Ready pod/copy
kubectl -n chatbot cp data/. copy:/app/data
kubectl -n chatbot delete pod copy
kubectl -n chatbot scale deploy/chatbot-chatbotv2-api --replicas=1
```

---

## Ingesting documents

With `ingestion.enabled: true` the chart adds a CronJob that never runs on its
own (`suspend: true`). It is the template of a one-off Job running
`sme-ingest-docsvc` with the backend's settings and secrets, on the same
volume. Set the `DOCSVC_*` settings in `config` and
`DOCSVC_READ_CLIENT_SECRET` in `secrets` (see
[`docsvc-ingestion.md`](docsvc-ingestion.md) for how to get them), and the
command's arguments in `ingestion.args`.

To index an S3-compatible bucket instead, set
`ingestion.command: ["sme-ingest-s3"]`, the `S3_*` settings in `config`, and
`S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` in `secrets` (see
[`s3-ingestion.md`](s3-ingestion.md)). One Job runs one ingestor; with both
sources, create one Job per source, one after the other.

**Stop the backend first.** Chroma's on-disk store must not be written by one
process while another has it open. Scaling the backend back up afterwards
makes it open the updated store fresh.

**The chatbot is down for the whole run.** A full sync can take hours. During
that time the Gradio page still loads, but every question fails, because the
backend has no pods. Plan the run for a quiet window, and use
`ingestion.args` (e.g. `--limit`, `--category`) to keep it short where you
can.

```bash
kubectl -n chatbot scale deploy/chatbot-chatbotv2-api --replicas=0
JOB=ingest-$(date +%Y%m%d%H%M)
kubectl -n chatbot create job --from=cronjob/chatbot-chatbotv2-ingest "$JOB"
kubectl -n chatbot logs -f "job/$JOB"        # returns when the Job ends
kubectl -n chatbot get job "$JOB"            # COMPLETIONS 1/1 = success
kubectl -n chatbot scale deploy/chatbot-chatbotv2-api --replicas=1
```

With a `ReadWriteOnce` claim, stopping the backend is also what lets the Job
mount the volume on whichever node it lands. The Job does not retry
(`backoffLimit: 0`): read its log, fix the cause, and create a new one.

**Do not run `helm upgrade` (or `helm rollback`) while the Job runs.** Either
one sets the backend back to `api.replicaCount` replicas, which then open the
store the Job is still writing, or wait for a volume it still holds.

---

## Exposing the services

Without an ingress, reach the services with `kubectl port-forward` (the
install notes print the commands). To expose them, enable the ingress and
route each host or path to `gradio` or `api`:

```yaml
ingress:
  enabled: true
  className: nginx
  annotations:
    # answers stream for a while: don't cut them at the default 60 s
    nginx.ingress.kubernetes.io/proxy-read-timeout: "600"
  hosts:
    - host: chatbot.example.com
      paths:
        - path: /
          pathType: Prefix
          backend: gradio
  tls:
    - secretName: chatbot-tls
      hosts:
        - chatbot.example.com
```

**The Gradio frontend has no login unless you set `gradio.auth`.** It only
works in `dev` mode (see
[Authentication and the Gradio frontend](#authentication-and-the-gradio-frontend)),
so whoever reaches it can query every document. `gradio.auth` adds a login
page, but it is a basic gate, not a login per user: one username and password
shared by everyone, with no lockout after failed tries, and every user reaches
the backend as the same `gradio.userId`. With it, use a long random password
and TLS on the ingress. The chart refuses it with `gradio.replicaCount` above 1,
since each replica only knows the logins it took itself. For real per-user access, keep the host internal, or
put authentication in front of it at the ingress: for example
[oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/), or the
ingress-nginx `nginx.ingress.kubernetes.io/auth-url` and `auth-signin`
annotations. A `gradio.service.type` of `NodePort` or `LoadBalancer` goes
around the ingress and its authentication. The install notes warn about an
ingress that routes to a frontend without a login, and about such a Service
type.

**The API needs `AUTH_MODE=jwt` to be exposed.** In `dev` mode it trusts every
caller, so the chart refuses an ingress path to `api`, and any
`api.service.type` other than `ClusterIP`, unless `config.AUTH_MODE` is `jwt`. Set `gradio.enabled: false` in that setup:
[`ci/api-only-values.yaml`](../../charts/chatbotv2/ci/api-only-values.yaml) is
an example.

**The MCP endpoint** (`config.MCP_ENABLED`) is served by the api at `/mcp`,
with its OAuth metadata under `/.well-known/oauth-protected-resource`: route
both to `api`, and list the ingress host in `config.MCP_ALLOWED_HOSTS`, or
every MCP request gets `421`. The chart refuses to render without it, and in
jwt mode without `config.MCP_RESOURCE_URL`. Setup and the Entra side:
[`mcp-server.md`](mcp-server.md).

---

## Upgrading and rolling back

```bash
helm upgrade chatbot charts/chatbotv2 -n chatbot -f my-values.yaml --wait
helm rollback chatbot -n chatbot       # previous revision, image tag included
```

A chart from a newer checkout deploys its own `appVersion` unless
`image.tag` is pinned. `GET /health` reports the running version.

**To chart 0.6.0, the first with one image per role:**

- If your values pin `image.tag` to 2.6.0 or older, change it.
- If your values set `image.repository`, set `gradio.image.repository` and
  `ingestion.image.repository` too. The backend's image no longer runs the
  frontend or the ingestion.

---

## Logs and metrics

The pods log to stdout, so the cluster's own log collection picks them up. The
chart has no equivalent of the compose `alloy` service: point the backend at
the cluster's own OpenTelemetry collector instead. OTLP export is configured
like any other setting (see the OpenTelemetry block of
[`.env.example`](../../.env.example)), with the collector's credentials in
`secrets`:

```yaml
config:
  OTEL_METRICS_ENABLED: "true"
  OTEL_EXPORTER_OTLP_ENDPOINT: http://otel-collector.monitoring:4318
  OTEL_RESOURCE_ATTRIBUTES: deployment.environment.name=prod
secrets:
  OTEL_EXPORTER_OTLP_HEADERS: Authorization=Basic%20...
```

`OTEL_LOGS_ENABLED=true` also sends the log records over OTLP: turn it on only
if the cluster's log collection does not already pick up stdout, or every line
arrives twice. For TLS to the collector, mount the CA bundle or client
certificate with `api.extraVolumes` / `api.extraVolumeMounts` and point the
`OTEL_EXPORTER_OTLP_METRICS_CERTIFICATE` & co. settings at it. Langfuse
tracing works the same way (`config.LANGFUSE_ENABLED`, keys in `secrets`).

---

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `helm install` fails with `... is required` / `... not both` | A required or contradictory value: the message names it |
| Backend pod `Pending`, event `Multi-Attach error` or no volume | A `ReadWriteOnce` claim still attached elsewhere: an ingestion Job or a copy pod is still running |
| Backend pod restarts while many chats run | The liveness probe gave up on `/health`, which waits for a free worker thread when the backend is busy. The defaults tolerate 5 minutes of that; raise `api.livenessProbe.failureThreshold` if your load needs more |
| Gradio pod stays in `Init:0/1` | Its init container waits for the backend's `/health`: check the backend pod |
| Backend log: `Vector store not found at data/chroma_docsvc_db` | The claim has no stores yet: see [Populating the stores](#populating-the-stores) |
| Ingestion Job fails with `DocumentService credentials are not configured` | `DOCSVC_*` missing from `config`, or `DOCSVC_READ_CLIENT_SECRET` from `secrets` |
| Answers cut off after about a minute behind an ingress | The ingress controller's read timeout: see [Exposing the services](#exposing-the-services) |

---

## Testing the chart

CI ([`ci-helm.yml`](../../.github/workflows/ci-helm.yml)) runs on every change
under `charts/`:

- `helm lint` and kubeconform over the values files in `charts/chatbotv2/ci/`
- [`charts/chatbotv2/ci/test-render.sh`](../../charts/chatbotv2/ci/test-render.sh):
  invalid values fail the render, and the rendered objects keep the rules above
- an install on kind, followed by `helm test`

Locally, with `helm` on the PATH:

```bash
charts/chatbotv2/ci/test-render.sh
```
