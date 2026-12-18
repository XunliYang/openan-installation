# OpenAN Platform Helm Chart

> **Offline-install line.** This chart is maintained on the offline-install line with its own templates and implements the account (OC admin seeding), model (full models.yaml mount) and frontend (openan-portal) contracts for offline deployments. For connected clusters use the maintained online chart; for a single offline Docker host use `offline-install-compose`. See [QUICKSTART.md](../QUICKSTART.md).


Helm Chart for deploying the OpenAN platform on Kubernetes.

## Components

| Component | Description | Port |
|-----------|-------------|------|
| **Registry Center** | Agent Card registration, discovery, and semantic search | 5000 |
| **Orchestration Center** | PSOP generation and workflow execution | 5001 |
| **Frontend** | Unified web entry (openan-portal by default, or workflow-designer) | 80 |
| **PostgreSQL** | Shared database (default, `database.type=postgresql`) | 5432 |
| **MySQL** | Shared database (optional, `database.type=mysql`) | 3306 |

## Prerequisites

- Kubernetes 1.33+ (v1.33 verified in the field; the bundled kubectl is v1.34 and works against it)
- Helm 3.19+
- Ingress Controller (Nginx) for external access

## File Structure

```
chart/
├── Chart.yaml
├── values.yaml
└── templates/
    ├── _helpers.tpl
    ├── ingress.yaml
    ├── NOTES.txt
    ├── validate.yaml
    ├── database/
    │   ├── init/
    │   ├── statefulset.yaml
    │   ├── storage.yaml
    │   └── validate.yaml
    ├── registry-center/
    │   ├── configmap.yaml
    │   ├── deployment.yaml
    │   ├── models.yaml
    │   ├── secret.yaml
    │   ├── service.yaml
    │   ├── tls-secret.yaml
    │   └── signing-secret.yaml
    ├── orchestration-center/
    │   ├── admin-secret.yaml
    │   ├── configmap.yaml
    │   ├── deployment.yaml
    │   ├── models.yaml
    │   ├── secret.yaml
    │   ├── service.yaml
    │   ├── tls-secret.yaml
    │   └── hpa.yaml
    └── openan-frontend/
        ├── configmap.yaml
        ├── deployment.yaml
        ├── service.yaml
        └── hpa.yaml
```

## Quick Start

### Install

`helm upgrade --install` is the standard entry point (idempotent: installs
the release when absent, applies the values when present):

```bash
# Recommended: start from the commented template — it references the
# Secrets the platform needs and points every image at your registry.
# Replace <REG_HOST> with your registry host:port first.
cp example.values.yaml values-custom.yaml
helm upgrade --install openan ./chart -n openan --create-namespace \
    -f values-custom.yaml

# Default configuration from values.yaml
helm upgrade --install openan ./chart -n openan --create-namespace

# Command-line overrides (dedicated LLM key Secret, never inline apiKey)
helm upgrade --install openan ./chart -n openan --create-namespace \
  --set database.password=your-password \
  --set registry.llm.chat.existingSecret=openan-rc-llm-keys-rev-0000000000000001 \
  --set registry.llm.chat.existingSecretKey=registry-llm-chat-api-key \
  --set registry.llmRevision=rev-0000000000000001

# Custom image registry
helm upgrade --install openan ./chart -n openan --create-namespace \
  --set registry.image.repository=harbor.example.com/openan/registry-center \
  --set orchestration.image.repository=harbor.example.com/openan/orchestration-center \
  --set frontend.image.repository=harbor.example.com/openan/openan-portal
```

The chart renders fixed model ConfigMaps `registry-center-models` and
`orchestration-center-models` unless `registry.modelsConfigMap` /
`orchestration.modelsConfigMap` points at an existing complete `models.yaml`;
LLM API keys come from dedicated Secrets (see
[LLM configuration](#llm-configuration-model-configmaps-and-key-secrets)).

> Pure-Helm deployments from an offline bundle still require the
> prerequisites `install.sh` would handle: a reachable image registry,
> ingress-nginx (IngressClass `nginx`) and the referenced Secrets — see the
> header of [example.values.yaml](../example.values.yaml).

### Verify

```bash
helm status openan -n openan
kubectl get pods -n openan
kubectl get ingress -n openan
```

### Access Services

#### LoadBalancer (Recommended)

```bash
INGRESS_IP=$(kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
echo "http://$INGRESS_IP/"
```

| Service | URL |
|---------|-----|
| Frontend | `http://<INGRESS_IP>/` |
| Registry API | `http://<INGRESS_IP>/registry/rest/v1/registry-center/agent-cards` (also `/api/registry/...`) |
| Orchestration API | `http://<INGRESS_IP>/api/orchestrate/rest/v1/orchestrate/agent-cards` |

#### NodePort (Frontend Only)

```bash
NODE_PORT=$(kubectl get svc -n openan openan-frontend -o jsonpath='{.spec.ports[0].nodePort}')
NODE_IP=$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
echo "http://$NODE_IP:$NODE_PORT/"
```

#### Port Forwarding

```bash
kubectl -n openan port-forward svc/registry-center 5000:5000
kubectl -n openan port-forward svc/orchestration-center 5001:5001
kubectl -n openan port-forward svc/openan-frontend 8080:80
```

## Configuration Parameters

### Global

| Parameter | Description | Default |
|-----------|-------------|---------|
| `namespace` | Kubernetes namespace | `openan` |
| `createNamespace` | Helm creates the namespace | `true` |
| `database.type` | Database backend: `postgresql` or `mysql` | `postgresql` |
| `https.enabled` | Serve registry/orchestration over HTTPS in-cluster (installer default) | `false` |
| `https.verifyClient` | Require client certificates (mTLS) on registry | `false` |

### Database (unified contract)

`database.type` selects the backend. A type present in `database.backends`
(currently `postgresql` and `mysql`) is bundled and rendered from its
descriptor; any other lowercase type (for example `gauss`) is an external
database and requires `database.host`, `database.port` and
`database.existingSecret`.

| Parameter | Description | Default |
|-----------|-------------|---------|
| `database.type` | Bundled (`postgresql`, `mysql`) or external lowercase type | `postgresql` |
| `database.host` | External database host | `""` |
| `database.port` | External database port (`null` = bundled descriptor default) | `null` |
| `database.existingSecret` | Secret carrying the DB credential (bundled: descriptor key; external: `database.passwordKey`) | `""` |
| `database.password` | Inline evaluation fallback, required when `existingSecret` is empty | `""` |
| `database.passwordKey` | Existing-secret key for external types | `password` |
| `database.storage.size` | Storage size | `20Gi` |
| `database.storage.storageClassName` | StorageClass name | `""` |
| `database.storage.createStorageClass` | Auto-create StorageClass | `false` |
| `database.storage.createPV` | Auto-create PV | `false` |
| `database.storage.useHostPath` | Use hostPath (single-node) | `false` |
| `database.storage.hostPath` | hostPath override (empty = backend descriptor default) | `""` |
| `database.storage.nodeName` | Node for local PV affinity | `""` |
| `database.storage.reclaimPolicy` | Reclaim policy | `Retain` |
| `database.storage.setDefault` | Mark StorageClass as default | `false` |
| `database.backends.<type>.image` | Bundled database image | `postgres:15-alpine` / `mysql:8.4.3` |

### Registry Center

| Parameter | Description | Default |
|-----------|-------------|---------|
| `registry.enabled` | Enable Registry Center | `true` |
| `registry.replicas` | Replica count | `2` |
| `registry.image.repository` | Image repository | `ghcr.io/project-openan/registry-center` |
| `registry.image.tag` | Image tag | `v1.0.0` |
| `registry.image.pullPolicy` | Image pull policy | `IfNotPresent` |
| `registry.port` | Service port | `5000` |
| `registry.signatureValidationEnabled` | Validate JWS signatures on AgentCards (`REGISTRY_SIGNATURE_VALIDATION_ENABLED`) | `false` |
| `registry.modelsConfigMap` | Existing ConfigMap with `models.yaml`; when set, the chart does not render `registry-center-models` and Pods mount this name | `""` |
| `registry.llmRevision` | Non-secret revision; change to roll Pods (`checksum/llm`) after updating an external models ConfigMap or LLM key Secret | `""` |
| `registry.llm.chat.model` | Chat model | `your-chat-model` |
| `registry.llm.chat.url` | Chat API URL | `https://your-llm-provider.com/v1/chat/completions` |
| `registry.llm.chat.apiKey` | Inline Chat API key fallback (default empty; prefer a dedicated Secret) | `""` |
| `registry.llm.chat.existingSecret` | Dedicated Secret containing the Chat API key | `""` |
| `registry.llm.chat.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `registry-llm-chat-api-key` |
| `registry.llm.embed.model` | Embed model (optional; empty disables) | `""` |
| `registry.llm.embed.url` | Embed API URL (optional; empty disables) | `""` |
| `registry.llm.embed.apiKey` | Inline Embed API key fallback | `""` |
| `registry.llm.embed.existingSecret` | Dedicated Secret containing the Embed API key | `""` |
| `registry.llm.embed.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `registry-llm-embed-api-key` |
| `registry.llm.rerank.model` | Rerank model (optional; empty disables) | `""` |
| `registry.llm.rerank.url` | Rerank API URL (optional; empty disables) | `""` |
| `registry.llm.rerank.apiKey` | Inline Rerank API key fallback | `""` |
| `registry.llm.rerank.existingSecret` | Dedicated Secret containing the Rerank API key | `""` |
| `registry.llm.rerank.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `registry-llm-rerank-api-key` |
| `registry.vectordb.enabled` | Enable VectorDB (Milvus) | `false` |
| `registry.vectordb.host` | VectorDB address | `""` |
| `registry.vectordb.port` | VectorDB port | `19530` |
| `registry.tls.mode` | TLS mode: `auto` / `secret` / `off` | `auto` |
| `registry.tls.existingSecret` | TLS Secret name | `""` |
| `registry.ingressClientSecret` | Ingress upstream client material (tls.crt, tls.key, ca.crt) for backend verification/mTLS | `""` |
| `registry.signing.mode` | Signing cert mode: `auto` / `secret` / `off` | `auto` |
| `registry.signing.existingSecret` | Signing cert Secret name | `""` |
| `registry.resources.requests` | Resource requests | `cpu: 250m, memory: 256Mi` |
| `registry.resources.limits` | Resource limits | `cpu: 500m, memory: 512Mi` |

### Orchestration Center

| Parameter | Description | Default |
|-----------|-------------|---------|
| `orchestration.enabled` | Enable Orchestration Center | `true` |
| `orchestration.replicas` | Replica count | `1` |
| `orchestration.image.repository` | Image repository | `ghcr.io/project-openan/orchestration-center` |
| `orchestration.image.tag` | Image tag | `v1.0.0` |
| `orchestration.image.pullPolicy` | Image pull policy | `IfNotPresent` |
| `orchestration.port` | Service port | `5001` |
| `orchestration.agentRegistryUrl` | Registry Center URL | `""` (auto-discovered) |
| `orchestration.admin.initialPassword` | Initial admin password for portal login (empty = not injected) | `""` |
| `orchestration.admin.existingSecret` | Existing Secret (key admin-password) | `""` |
| `orchestration.tls.mode` | TLS mode: `auto` / `secret` / `off` (rendered when `https.enabled=true`) | `auto` |
| `orchestration.tls.existingSecret` | TLS Secret name | `""` |
| `orchestration.ingressClientSecret` | Ingress upstream client material (tls.crt, tls.key, ca.crt) for backend verification/mTLS | `""` |
| `orchestration.clientVerifyServer` | Verify the registry server certificate on OC->RC outbound TLS | `false` |
| `orchestration.registryClientSecret` | OC->RC client material: trust.cer (+ client.cer, client_key.pem for mTLS) | `""` |
| `orchestration.modelsConfigMap` | Existing complete `models.yaml` ConfigMap; when set, the chart does not render `orchestration-center-models` and Pods mount this name | `""` |
| `orchestration.llmRevision` | Non-secret revision; change to roll Pods (`checksum/llm`) after updating an external models ConfigMap or LLM key Secret | `""` |
| `orchestration.runtimeSecret` | Optional Secret env for provider credentials / `A2AT_LLM_API_KEY` | `""` |
| `orchestration.llm.chat.model` | Chat model | `your-chat-model` |
| `orchestration.llm.chat.url` | Chat API URL | `https://your-llm-provider.com/v1/chat/completions` |
| `orchestration.llm.chat.apiKey` | Inline Chat API key fallback (default empty; prefer a dedicated Secret) | `""` |
| `orchestration.llm.chat.existingSecret` | Dedicated Secret containing the Chat API key | `""` |
| `orchestration.llm.chat.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `orchestration-llm-chat-api-key` |
| `orchestration.llm.embed.model` | Embed model (workflow semantic retrieval; optional, empty disables) | `""` |
| `orchestration.llm.embed.url` | Embed API URL (optional, empty disables) | `""` |
| `orchestration.llm.embed.apiKey` | Inline Embed API key fallback | `""` |
| `orchestration.llm.embed.existingSecret` | Dedicated Secret containing the Embed API key | `""` |
| `orchestration.llm.embed.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `orchestration-llm-embed-api-key` |
| `orchestration.llm.rerank.model` | Rerank model (optional top-N retrieval; empty disables) | `""` |
| `orchestration.llm.rerank.url` | Rerank API URL (optional, empty disables) | `""` |
| `orchestration.llm.rerank.apiKey` | Inline Rerank API key fallback | `""` |
| `orchestration.llm.rerank.existingSecret` | Dedicated Secret containing the Rerank API key | `""` |
| `orchestration.llm.rerank.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `orchestration-llm-rerank-api-key` |
| `orchestration.a2atLlm.provider` | A2A-T SDK negotiation LLM provider (use `openai`) | `""` |
| `orchestration.a2atLlm.model` | A2A-T SDK negotiation model (empty disables) | `""` |
| `orchestration.a2atLlm.baseUrl` | A2A-T SDK base URL | `""` |
| `orchestration.a2atLlm.existingSecret` | Dedicated Secret containing the A2A-T API key | `""` |
| `orchestration.a2atLlm.existingSecretKey` | Key in `existingSecret`; required when `existingSecret` is set | `orchestration-a2at-api-key` |
| `orchestration.hpa.enabled` | Enable HPA | `false` |
| `orchestration.hpa.minReplicas` | Minimum replicas | `1` |
| `orchestration.hpa.maxReplicas` | Maximum replicas | `10` |
| `orchestration.resources.requests` | Resource requests | `cpu: 250m, memory: 512Mi` |
| `orchestration.resources.limits` | Resource limits | `cpu: 1000m, memory: 1Gi` |

### Frontend

| Parameter | Description | Default |
|-----------|-------------|---------|
| `frontend.enabled` | Enable the unified web entry | `true` |
| `frontend.type` | Unified entry: portal / workflow-designer | `portal` |
| `frontend.replicas` | Replica count | `2` |
| `frontend.image.repository` | Image repository (empty = derived from `frontend.type`) | `ghcr.io/project-openan/openan-portal` |
| `frontend.image.tag` | Image tag | `v1.0.0` |
| `frontend.image.pullPolicy` | Image pull policy | `IfNotPresent` |
| `frontend.port` | Service port (the portal container listens on 8080) | `80` |
| `frontend.nodePort` | NodePort | `30191` |
| `frontend.nginxConfig` | Nginx configuration (workflow-designer type only) | See values.yaml |
| `frontend.hpa.enabled` | Enable HPA | `true` |
| `frontend.hpa.minReplicas` | Minimum replicas | `2` |
| `frontend.hpa.maxReplicas` | Maximum replicas | `10` |
| `frontend.resources.requests` | Resource requests | `cpu: 100m, memory: 128Mi` |
| `frontend.resources.limits` | Resource limits | `cpu: 500m, memory: 256Mi` |

### Ingress

| Parameter | Description | Default |
|-----------|-------------|---------|
| `ingress.enabled` | Enable Ingress | `true` |
| `ingress.className` | Ingress Class | `nginx` |
| `ingress.host` | Domain (empty for IP-based access) | `""` |
| `ingress.backendVerifyServer` | Verify upstream RC/OC certificates (proxy-ssl-verify); requires `*.ingressClientSecret` | `false` |
| `ingress.tls.enabled` | Enable TLS | `false` |
| `ingress.tls.secretName` | TLS Secret name | `openan-tls` |

### LLM configuration, model ConfigMaps and key Secrets

- **Model ConfigMaps:** the chart renders fixed ConfigMaps
  `registry-center-models` and `orchestration-center-models` unless
  `registry.modelsConfigMap` / `orchestration.modelsConfigMap` supplies an
  external complete `models.yaml`. `models.yaml` comes from canonical
  `registry.llm` / `orchestration.llm` entries for `chat`, `embed` and
  `rerank`; optional embed/rerank have empty model/url defaults and are omitted
  when `model` is empty. When an external `modelsConfigMap` is set, the chart
  does not render the default ConfigMap and Pods mount the named ConfigMap.
- **Providers:** the `llm.*` shortcut values support `openai_compatible`
  (default) and `openai`; use an external `modelsConfigMap` for other
  providers or auth extensions.
- **API keys:** `apiKey` defaults empty and is only an evaluation fallback.
  Canonical configured keys use dedicated
  `<component>.llm.<capability>.existingSecret` and `existingSecretKey`,
  injected into Pods as `LLM_<CAPABILITY>_API_KEY`. Default
  `existingSecretKey` values are `registry-llm-<capability>-api-key` and
  `orchestration-llm-<capability>-api-key`. When `existingSecret` is set,
  `existingSecretKey` is required and must be non-empty; the chart fails
  rendering with
  `<component>.llm.<capability>.existingSecretKey is required when existingSecret is set`
  if it is empty or missing.
- **Dedicated revisioned Secrets:** the installers create
  `<release>-rc-llm-keys-rev-<16 hex>` and
  `<release>-oc-llm-keys-rev-<16 hex>` containing keys
  `registry-llm-<capability>-api-key`,
  `orchestration-llm-<capability>-api-key`, and the dedicated A2AT key
  `orchestration-a2at-api-key`. One component Secret may carry all capability
  keys; each capability references its own key via `existingSecretKey`.
- **A2A-T SDK negotiation LLM (orchestration only):** configure
  `orchestration.a2atLlm.provider/model/baseUrl` and
  `orchestration.a2atLlm.existingSecret` /
  `orchestration.a2atLlm.existingSecretKey` (dedicated key
  `orchestration-a2at-api-key`). `existingSecretKey` is required whenever
  `existingSecret` is set (validated at render time). It is independent of
  `models.yaml`.
- **Pod rollout:** subPath model mounts and env Secret refs are not
  hot-reloaded. Change `registry.llmRevision` / `orchestration.llmRevision` to
  change the Deployment `checksum/llm` annotation and roll the affected Pods
  after updating an external models ConfigMap or key Secret.
- **Deprecated resources, cleanup and rollback:** after an installer Helm
  upgrade, superseded revisioned LLM Secrets and adopted legacy model
  ConfigMaps are marked `deprecated`, not deleted, so `helm rollback` can
  restore earlier revisions. Explicit cleanup:

  ```bash
  python3 scripts/lib/llm_contract.py cleanup \
    --namespace openan --release openan --installer offline --dry-run
  python3 scripts/lib/llm_contract.py cleanup \
    --namespace openan --release openan --installer offline
  ```

  `cleanup-legacy` is an alias with the same arguments; from the source tree
  use `containerized/common/llm_contract.py`. Cleanup deletes only deprecated
  installer-owned resources attributable to the selected release/installer —
  canonical revisioned LLM Secrets, legacy `<release>-llm-keys`, known default
  `openan-llm-keys` only for release `openan`, and release-prefixed ConfigMaps
  `<release>-...`; it checks unified ownership, refuses operator-owned/foreign
  resources, skips unprefixed legacy model ConfigMaps with a warning for manual
  cleanup, leaves active resources untouched, and disables rollback to cleaned
  revisions.

## Deployment Scenarios

### Production

```bash
helm upgrade --install openan-prod ./chart --namespace openan-prod --create-namespace -f values-prod.yaml
```

### Registry Only

```bash
helm upgrade --install openan ./chart -n openan --create-namespace \
  --set orchestration.enabled=false --set frontend.enabled=false
```

### External Database

```bash
helm upgrade --install openan ./chart -n openan --create-namespace \
  --set database.type=gauss \
  --set database.host=db.example.com \
  --set database.port=5432 \
  --set database.existingSecret=external-db-credentials \
  --set database.passwordKey=password
```

### MySQL Backend (bundled)

```bash
helm upgrade --install openan ./chart -n openan --create-namespace \
  --set database.type=mysql \
  --set database.existingSecret=openan-db-credentials
```

## Common Operations

```bash
# Upgrade
helm upgrade openan ./chart -n openan -f values.yaml

# Rotate an LLM key: create a new dedicated Secret, update the reference and
# llmRevision so Pods roll; do not delete old Secrets needed for helm rollback.
kubectl -n openan create secret generic openan-rc-llm-keys-rev-0000000000000001 \
  --from-literal=registry-llm-chat-api-key="<new-key>"
helm upgrade openan ./chart -n openan --reuse-values \
  --set registry.llm.chat.existingSecret=openan-rc-llm-keys-rev-0000000000000001 \
  --set registry.llm.chat.existingSecretKey=registry-llm-chat-api-key \
  --set registry.llmRevision=rev-0000000000000001

# Rollback (deprecated installer-owned LLM resources remain until explicit
# cleanup; cleanup disables rollback to cleaned revisions)
helm history openan -n openan
helm rollback openan 1 -n openan

# Uninstall
helm uninstall openan -n openan
kubectl delete pvc -n openan --all  # optional: remove data

# Logs
kubectl logs -n openan -l app=registry-center -f
kubectl logs -n openan -l app=orchestration-center -f
```

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                       openan namespace                           │
├──────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌──────────────┐      ┌───────────────────────────────────┐   │
│  │   Ingress    │─────▶│  Frontend (openan-portal)         │   │
│  │  (Nginx)     │      │  - Deployment (2 pods)            │   │
│  │  / → :80     │      │  - Service :80 (NodePort: 30191)  │   │
│  │  /api/       │      │  - HPA                            │   │
│  │  orchestrate │      └───────────────────────────────────┘   │
│  │  → :5001     │                      │                       │
│  │  /registry   │                      │ (portal proxy)        │
│  │  → :5000     │                      │                       │
│  │  /api/       │                      │                       │
│  │  registry    │                      │                       │
│  │  → :5000     │                      ▼                       │
│  └──────────────┘      ┌───────────────────────────────────┐  │
│                        │  Orchestration Center              │  │
│                        │  - Deployment (1 pod)              │  │
│                        │  - Service :5001                   │  │
│                        │  - HPA (optional)                  │  │
│                        └───────────────────────────────────┘  │
│                                  │                             │
│                                  ▼                             │
│                        ┌───────────────────────────────────┐  │
│                        │  Registry Center                   │  │
│                        │  - Deployment (2 pods)             │  │
│                        │  - Service :5000                   │  │
│                        └───────────────────────────────────┘  │
│                                  │                             │
│                                  ▼                             │
│                        ┌───────────────────────────────────┐  │
│                        │  Database (PostgreSQL or MySQL)    │  │
│                        │  - StatefulSet                     │  │
│                        │  - registry_center DB              │  │
│                        │  - orchestration_center DB         │  │
│                        │  - PVC 20Gi                        │  │
│                        └───────────────────────────────────┘  │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
```

**Ingress Path Rewrite Rules:**

| External Path | Backend | Rewrite |
|---------------|---------|---------|
| `/` | `openan-frontend:80` | None |
| `/api/orchestrate/rest/v1/orchestrate/...` | `orchestration-center:5001/rest/v1/orchestrate/...` | Strip `/api/orchestrate` |
| `/registry/rest/v1/registry-center/...` | `registry-center:5000/rest/v1/registry-center/...` | Strip `/registry` |
| `/api/registry/rest/v1/registry-center/...` | `registry-center:5000/rest/v1/registry-center/...` | Strip `/api/registry` |

## Certificate Management

Registry Center requires two types of certificates:

| Type | Purpose | Mount Path |
|------|---------|------------|
| TLS | HTTPS communication | `/opt/registry-center/etc/ssl` |
| JWS Signing | Agent Card signing | `/opt/registry-center/etc/sign_cert` |

| Mode | Description | Use Case |
|------|-------------|----------|
| `auto` (default) | Helm generates self-signed certs, stored in Secret, preserved across upgrades via `lookup` | Recommended |
| `secret` | User-provided K8S Secret | Production with official CA |
| `off` | Entrypoint generates per-pod, not persisted | Dev/debug only |

Custom certificates:

```bash
kubectl create secret generic registry-tls -n openan \
  --from-file=server.cer=./server.crt \
  --from-file=server_key.pem=./server.key \
  --from-file=trust.cer=./ca.crt

kubectl create secret generic registry-signing -n openan \
  --from-file=server.cer=./sign_cert/server.cer \
  --from-file=server_key.pem=./sign_cert/server_key.pem \
  --from-file=cert_pwd=./sign_cert/cert_pwd.txt
```

```yaml
registry:
  tls:
    mode: secret
    existingSecret: registry-tls
  signing:
    mode: secret
    existingSecret: registry-signing
```

## Troubleshooting

| Issue | Command |
|-------|---------|
| Namespace conflict | `kubectl delete namespace openan` then reinstall, or `--set createNamespace=false` |
| Pod cannot start | `kubectl -n openan describe pod <pod-name>` |
| Database connection | `kubectl -n openan logs -l app=openan-postgres` (or `app=openan-mysql`) |
| Ingress not accessible | `kubectl -n openan describe ingress` |
| Certificate issues | `kubectl -n openan get secret registry-center-tls registry-center-signing` |

## Upgrade notes

- The frontend Service/Deployment is renamed `workflow-designer` → `openan-frontend`
  and defaults to the openan-portal image (`frontend.type=portal`). Set
  `FRONTEND_TYPE=workflow-designer` to keep the legacy frontend.
- A new `/api/registry` ingress route exposes the registry API directly.
- The chart renders fixed `registry-center-models` and
  `orchestration-center-models` ConfigMaps from canonical
  `registry.llm` / `orchestration.llm` values (chat, embed, optional rerank,
  plus orchestration A2AT via `orchestration.a2atLlm`), or mounts an external
  `modelsConfigMap`. LLM keys use dedicated `existingSecret`/`existingSecretKey`
  references; installers create revisioned `<release>-rc-llm-keys-rev-<16 hex>`
  / `<release>-oc-llm-keys-rev-<16 hex>` Secrets. Superseded Secrets and
  adopted legacy model ConfigMaps are kept deprecated for `helm rollback` until
  explicit cleanup, which disables rollback to cleaned revisions.
- `orchestration.admin.initialPassword` seeds the portal login account.

## Related Documentation

- [Quick Start](../QUICKSTART.md)
- [Image Build Guide](../../build/README.md)

## License

Apache License 2.0
