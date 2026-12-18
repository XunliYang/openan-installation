# OpenAN Online Container Quickstart

[中文](QUICKSTART.zh.md) · [Full deployment contract](../TRANSPORT_DEPLOYMENT.md)

## Prerequisites

- Linux or macOS with internet access (application images and the pinned infrastructure manifests are fetched online)
- A Kubernetes cluster (v1.25+) reachable with `kubectl`
- Helm 3.14+ (verified with 3.14.2; the chart uses no newer features) and python3
- A default StorageClass for the in-cluster SQL and runtime claims — clusters without one can accept the wizard's local hostPath fallback (evaluation, single-node)
- No host tool is installed without asking: missing kubectl/helm (and Docker for source builds on Linux) can be auto-installed after an explicit interactive confirmation using the official installers; python3 and Docker Desktop stay manual
- The interactive wizard reads secrets from the terminal (getpass); run `./install.sh` from a real TTY. CI and automation use `./install.sh --values` with pre-created Secrets

## Step 1: Interactive install

```bash
cd containerized/online-install
./install.sh
```

The installer orchestrates four phases (`./install.sh --help` shows the short
flow). Release and namespace default to `openan` without prompts (override
with `--release`/`--namespace`); building from source is flag-driven, not a
prompt (`--tag` with `--registry-release` and `--orchestration-release`,
`docker login` to the target registry first).

- **[1/4] Preflight**
  - Checks kubectl, helm and python3; verifies the cluster is reachable; prints the kubectl client version and the release/namespace in use.
  - Missing kubectl/helm are offered for automatic installation (official installers, explicit confirmation only; python3 stays manual).

- **[2/4] Infrastructure**
  - Skipped when MetalLB and ingress-nginx are both detected.
  - Otherwise it can install the pinned MetalLB v0.16.1 and ingress-nginx controller-v1.15.1 manifests, then prompt for a MetalLB IP pool on bare metal (e.g. `192.168.1.200-192.168.1.250`, leave empty to skip).

- **[3/4] Application** — the guided wizard (configure.py) asks for:
  - **Components** — registry / orchestration / both.
  - **Image tags** — no default: old `v1.0.0` images are not compatible with the current chart; one shared tag, or per-component registry/orchestration/frontend tags.
  - **Models** — generated from chat LLM answers with a connectivity probe, plus **optional embed/rerank models** per component for semantic search/retrieval and an optional **A2A-T SDK negotiation model** for orchestration / existing ConfigMaps.
  - **Signing** — auto demo / existing Secret.
  - **Passwords** — the initial admin password (8+ characters with lower/upper/digit/special classes; asked when orchestration is selected) and the database password (shared by the seeded app users).
  - **Agent registry URL** (http(s)://...) — additionally asked when only orchestration is selected.
  - **SQL hosting** —
    - *in-cluster*: backend menu from the chart's `database.backends` data (postgresql, mysql; adding a backend to the chart adds it to the menu without wizard changes);
    - *external SQL*: type/host/port; the type passes through to the services verbatim, so the services must support it; the databases/users must already exist.
  - **Storage** (not asked) — picks the cluster's default StorageClass and falls back automatically to node-pinned local hostPath PVs (single-node) when none exists.
  - **HTTPS entry** (not asked) — with HTTPS enabled, the wizard discovers the external entry automatically: the ingress-nginx LoadBalancer VIP when a MetalLB pool assigned one (access `https://<VIP>/`), otherwise the first node IP (access `https://<node-IP>:<NodePort>/` after the NodePort patch below). Both addresses are signed into the certificate SAN and the entry IP becomes the Ingress host (the chart renders a catch-all rule — Kubernetes rejects IP hosts in rules[]). DNS-name routing stays a reviewed-values feature for production.
  - **Secret handling** — secrets go only to Kubernetes Secrets via kubectl stdin; the wizard writes just the non-secret `deployment.generated.json` and never overwrites existing value files. Wizard-created objects carry the unified installer ownership metadata (`app.kubernetes.io/managed-by: openan-installer` label and `openan.kubernetes.io/installer: online` annotation): runtime/database/admin/credential/TLS Secrets are reused on a re-run; the Chart renders model ConfigMaps from canonical values; a `now` LLM run creates a new revisioned dedicated LLM key Secret. Objects created outside the wizard or with conflicting ownership (including Helm resources belonging to another release) are refused. Legacy `openan-online-installer`-labelled resources are accepted only as input to the one-time `migrate-legacy` command, never by normal re-runs.
  - **Interrupted run?** Simply re-run the wizard: wizard-labelled Secrets/ConfigMaps are adopted (ordinary credentials keep their previous values; the LLM step below controls whether LLM settings are rebuilt, kept or cleared), while objects created outside the wizard are still refused. Re-running when `deployment.generated.json` already exists asks whether to regenerate it (default keeps the file and prints the `--values` re-deploy command).

#### LLM configuration on rerun: now / keep / clear

Re-run `./install.sh` (answer yes to regenerate `deployment.generated.json` when asked). In **Step 4 (LLM Configuration)** choose one of:

- **now** — default on a fresh install (existing releases default to `keep`). Collects chat per enabled component, optional embed/rerank per component, and orchestration's optional A2A-T SDK negotiation model (A2AT). It creates new dedicated revisioned Secrets `<release>-rc-llm-keys-rev-<16 hex>` and `<release>-oc-llm-keys-rev-<16 hex>` (keys `registry-llm-<capability>-api-key`, `orchestration-llm-<capability>-api-key`, and the dedicated A2AT key `orchestration-a2at-api-key`). The Chart renders fixed model ConfigMaps `registry-center-models` / `orchestration-center-models` from the canonical values, and the new `registry.llmRevision` / `orchestration.llmRevision` rolls the affected Deployments. Use `now` to change models/URLs or rotate LLM API keys — do not delete any Secret (including the runtime Secrets or any LLM key Secret) to rotate LLM credentials.
- **keep** — preserves the existing LLM model/URL values, secret references, `existingSecretKey`s, A2AT settings and `llmRevision`; creates no new LLM Secret. Requires previous canonical values (or a `migrate-legacy` handoff).
- **clear** — explicitly renders the Chart placeholder models (`your-chat-model` / placeholder URL), clears LLM secret references and `llmRevision`, and creates no LLM Secret. On a fresh install `clear` means "skip LLM setup for now" (configure later with `now`).

Supported capabilities are chat, embed and rerank for both registry and orchestration; orchestration additionally supports the A2AT SDK negotiation model. Embed/rerank are optional per component and are disabled when their model, URL and key are empty. The A2AT key is dedicated (`orchestration-a2at-api-key`) inside the orchestration revisioned Secret, separate from chat/embed/rerank keys.

An LLM change touches only the LLM Secrets, the Chart-rendered model ConfigMaps and `llmRevision`/Deployment rolls. Runtime Secrets (`<release>-rc-runtime`, `<release>-oc-runtime`), database/admin/credential/TLS Secrets are reused and untouched; replacing or rotating LLM configuration does not regenerate the admin password, integration keys, registry access token, database credentials or TLS material.

After a successful Helm upgrade the installer marks superseded revisioned LLM Secrets deprecated instead of deleting them, so `helm rollback` can still reference them. Physical cleanup is explicit (see below) and disables rollback to cleaned revisions.

For reviewed `--values`/native Helm deployments, create the dedicated key Secret(s) yourself, set canonical `registry.llm.<capability>.model/url/existingSecret/existingSecretKey` and `orchestration.llm...` (or `orchestration.a2atLlm.provider/model/baseUrl/existingSecret/existingSecretKey`; `existingSecretKey` is required whenever `existingSecret` is set) so the Chart renders the models ConfigMaps, then change `registry.llmRevision` / `orchestration.llmRevision` to roll Pods after updating an external models ConfigMap or key Secret. `install.sh --values` is non-interactive: it only lints and runs `helm upgrade --install`; it does not run the wizard, create revisioned LLM Secrets, or retire old LLM revisions. Supply canonical values/Secrets yourself and invoke cleanup explicitly when retiring revisions. Likewise `helm upgrade --reuse-values` does not apply new model/URL/secret/`llmRevision` fields unless you explicitly supply the complete canonical LLM block, and it does not retire old revisions.

#### Migrating from the legacy installer (one-time)

Online and offline installers share one LLM contract and unified ownership metadata. There is no downgrade or mixed old/new installer support: do not run old installer scripts or old charts against a release managed by this line, and do not downgrade to the old installer after upgrading.

Legacy installers used old labels (`openan-online-installer` / `openan-offline-installer`) and a shared legacy LLM Secret layout (offline: `openan-llm-keys` with keys such as `registry-chat` / `orch-chat`; online: LLM keys stored in `<release>-rc-runtime` / `<release>-oc-runtime`). Those names are migration inputs only; normal runs use unified metadata and revisioned Secrets and refuse operator-owned or foreign resources.

Run `migrate-legacy` once, reviewing first with `--dry-run`:

```bash
# Online source tree (online installer):
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer online \
  --helm-bin <helm> --dry-run
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer online \
  --helm-bin <helm> --handoff <path>

# Offline bundle (on the offline machine; use its bundled kubectl/helm):
KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
  python3 <bundle>/scripts/lib/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer offline \
  --helm-bin <bundle>/deps/bin/helm-linux-<arch> --dry-run
KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
  python3 <bundle>/scripts/lib/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer offline \
  --helm-bin <bundle>/deps/bin/helm-linux-<arch> --handoff <path>
```

Required flags: `--namespace`, `--release`, `--installer online|offline`, `--helm-bin <helm>` (default `helm`), `--dry-run`, and `--handoff <path>` (apply mode). `KUBECTL_BIN` selects the kubectl used by the shared module (offline `install.sh` exports its resolved bundled kubectl automatically; standalone commands set it explicitly). The handoff file is non-secret JSON written with mode 0600; on POSIX, loading an existing handoff requires mode exactly 0600 (`chmod 600 <path>`). The command creates the new revisioned Secrets, adopts legacy-labelled installer resources (marking old shared LLM Secrets/model ConfigMaps deprecated) and writes the handoff; it refuses Helm ownership conflicts — remediate those through Helm, not by deleting operator resources.

Then rerun the installer choosing **keep**:

- Online: `./install.sh --llm-handoff <path>` (or `LLM_HANDOFF_FILE=<path> ./install.sh`), then answer **keep** at the LLM step. The flag and environment variable are interactive-mode only; `--values` ignores them.
- Offline: set `LLM_HANDOFF_FILE=<path>` in `config.env` and `LLM_MODE="keep"` (or omit `LLM_MODE` on an existing release with no LLM model fields), then run `scripts/install.sh --config config.env`. After a successful upgrade the installer clears the persisted `LLM_HANDOFF_FILE`; canonical Helm values take precedence afterwards. The handoff is ignored when canonical Helm values are already present, and ignored for `configure`/`clear`.

#### Explicit cleanup of deprecated resources

Superseded revisioned LLM Secrets and legacy model ConfigMaps adopted as deprecated are kept after a successful Helm upgrade so `helm rollback` can restore earlier revisions. They are never deleted by a normal install/rerun. Delete them only with the explicit cleanup command (preview with `--dry-run`):

```bash
# Online source tree:
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py cleanup \
  --namespace <namespace> --release <release> --installer online --dry-run
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py cleanup \
  --namespace <namespace> --release <release> --installer online

# Offline bundle:
KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
  python3 <bundle>/scripts/lib/llm_contract.py cleanup \
  --namespace <namespace> --release <release> --installer offline --dry-run

# `cleanup-legacy` is an alias with the same arguments.
```

Cleanup deletes only deprecated installer-owned Secrets/ConfigMaps matching the selected installer and `--release`; it checks unified ownership and refuses foreign/operator-owned resources. It targets canonical revisioned LLM Secrets `<release>-<rc|oc>-llm-keys-rev-<16 hex>`, legacy `<release>-llm-keys`, the known unprefixed default legacy secret `openan-llm-keys` only for release `openan`, and release-prefixed deprecated ConfigMaps `<release>-...`. Unprefixed legacy model ConfigMaps (`registry-center-models` / `orchestration-center-models`) are not attributable to a release and are skipped with a warning for manual cleanup. Active (current revision) resources are untouched. **Cleanup disables rollback to cleaned revisions**: once a deprecated Secret/ConfigMap is deleted, `helm rollback` to a revision that references it will not restore it. `uninstall.sh` invokes cleanup with warning-only failure semantics; failures are warnings, and cleanup can be rerun.

- **[4/4] Deploy**
  - Prints a non-secret deployment summary (release/namespace, components, image tags, SQL, storage, models, signing, ingress host) and asks for confirmation before running `helm upgrade --install --wait`.
  - Cancelling keeps the generated values and the Secrets/ConfigMaps the wizard already created (it is not transactional).
  - When orchestration is selected, the installer also offers to start the **agent examples server** (demo agents) inside the orchestration-center pod: `samples/start_agents_server.py` via `kubectl exec`, health-checked on port 8903, log at `/tmp/agents-server.log` (answer no to skip; it is a demo convenience, not a chart resource, and does not survive pod restarts).
  - Log in with the admin account configured in the wizard.

## Step 2: Verify deployment

```bash
kubectl -n openan get pods,svc,ingress
```

- Pods: `registry-center-*`, `orchestration-center-*`, `openan-frontend-*` (plus `openan-postgres-0` for in-cluster SQL) should reach `Running`.
- Services: `openan-frontend` (NodePort), `registry-center`, `orchestration-center`, `openan-postgres`.
- Ingresses: `openan-frontend-ingress`, `openan-orchestration-ingress`, `openan-registry-ingress` with the LoadBalancer address in `ADDRESS`.

## Step 3: Access the platform

The LoadBalancer IP is preferred:

```bash
kubectl -n ingress-nginx get svc ingress-nginx-controller   # EXTERNAL-IP
```

Open `http://<EXTERNAL-IP>/` with HTTPS disabled, or `https://<EXTERNAL-IP>/` with HTTPS enabled (the entry IP is discovered and signed automatically). Without a LoadBalancer IP the installer prints the NodePort fallback — with HTTPS enabled the certificate already carries the node IP, so after switching ingress-nginx to NodePort, `https://<node-IP>:30443/` verifies:

```bash
NODE_PORT=$(kubectl -n openan get svc openan-frontend -o jsonpath='{.spec.ports[0].nodePort}')
NODE_IP=$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
echo "http://${NODE_IP}:${NODE_PORT}/"
```

Log in with the admin account configured in the wizard and change the password in the web UI before API use.

### No MetalLB? Share a node IP through ingress-nginx + NodePort

Without an allocatable IP range, skip the MetalLB pool in phase [2/4] and
route everything through the single ingress edge on an existing node's IP
(services stay ClusterIP; the ingress routes by path):

```bash
kubectl -n ingress-nginx patch svc ingress-nginx-controller --type json -p '[
  {"op":"replace","path":"/spec/type","value":"NodePort"},
  {"op":"add","path":"/spec/ports/0/nodePort","value":30080},
  {"op":"add","path":"/spec/ports/1/nodePort","value":30443},
  {"op":"replace","path":"/spec/externalTrafficPolicy","value":"Cluster"}]'

# Open 30080/tcp (30443/tcp for the public-TLS entry) in the firewall, then:
#   http://<any-node-IP>:30080/
```

For quick testing or internal development without a routable pool, prefer
this or the NodePort fallback over forcing MetalLB L2 mode.

## HTTPS deployment

1. **MetalLB pool first**: a routable IP range must exist (the same IPAddressPool offered in phase [2/4]) so the ingress gets a stable IP; point DNS or an `/etc/hosts` entry at it.
2. **Generate certificates** with the in-repo standalone tool (Python `cryptography` package only; no source-tree checkout needed):

   ```bash
   pip install cryptography    # one-time, on the machine running the tool
   python3 tool/gen_certs.py \
       --out ./certs --namespace openan \
       --ingress-host openan.example.com [--ingress-ip <LB-IP> ...]
   # Output tree:
   #   certs/ca/{ca.cer, ca_key.pem, cert_pwd}
   #   certs/registry-center/{server.cer, server_key.pem, trust.cer, cert_pwd}
   #   certs/orchestration-center/{server.cer, server_key.pem, trust.cer, cert_pwd}
   #   certs/ingress/{tls.crt, tls.key, trust.cer}
   ```

   `--ingress-ip` is repeatable — add every address clients will type (MetalLB VIP, node IPs for a NodePort entry). For a bare-IP entry (`https://<IP>` direct) drop `--ingress-host` and pass `--ingress-ip <IP>` (the `openan.test` default is only a placeholder).

3. **Certificate Secrets**:

   ```bash
   kubectl create namespace openan 2>/dev/null || true
   kubectl -n openan create secret tls openan-tls \
       --cert=certs/ingress/tls.crt --key=certs/ingress/tls.key
   # For in-cluster service TLS additionally:
   kubectl -n openan create secret generic openan-rc-tls \
       --from-file=server.cer=certs/registry-center/server.cer \
       --from-file=server_key.pem=certs/registry-center/server_key.pem \
       --from-file=trust.cer=certs/registry-center/trust.cer \
       --from-file=cert_pwd=certs/registry-center/cert_pwd
   kubectl -n openan create secret generic openan-oc-tls \
       --from-file=server.cer=certs/orchestration-center/server.cer \
       --from-file=server_key.pem=certs/orchestration-center/server_key.pem \
       --from-file=trust.cer=certs/orchestration-center/trust.cer \
       --from-file=cert_pwd=certs/orchestration-center/cert_pwd
   ```

4. **Enable in values**: `ingress.host: openan.example.com` — or a bare IP for direct `https://<IP>` access — plus `ingress.tls.enabled: true`, `ingress.tls.secretName: openan-tls`, and `registry.tls.existingSecret: openan-rc-tls` / `orchestration.tls.existingSecret: openan-oc-tls` when in-cluster service TLS is on.
5. **ingress-nginx default certificate** (optional, serves non-matching hosts): create a Secret in the `ingress-nginx` namespace and set the controller argument `--default-ssl-certificate=ingress-nginx/<secret>`:

   ```bash
   kubectl -n ingress-nginx create secret tls default-tls --cert=tls.crt --key=tls.key
   kubectl -n ingress-nginx patch deployment ingress-nginx-controller --type=json \
       -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--default-ssl-certificate=ingress-nginx/default-tls"}]'
   ```

6. **In-cluster service TLS / mTLS**: see the [full deployment contract](../TRANSPORT_DEPLOYMENT.md).

## Automation / production (helm-native)

Prepare Kubernetes, Helm, ingress/storage, SQL databases and model/credential/PKI references from the contract.
Copy [deployment.yaml.example](deployment.yaml.example), set all tags and non-secret fields:

```bash
helm lint openan-chart --namespace openan -f deployment.yaml
helm template openan openan-chart --namespace openan -f deployment.yaml > rendered.yaml
helm upgrade --install openan openan-chart --namespace openan --create-namespace -f deployment.yaml --wait --timeout 10m
```

Namespace must match values. Never put secrets in values/--set; if legacy inline fields were intentionally used,
rendered output may contain them, so protect it. Verify APIs at the actual public entrance, not only probes.

`install.sh --values` is the non-interactive variant for prepared environments and CI
(`--skip-build` / `--skip-infra` / `--values ...` / `--release` / `--namespace`); for infrastructure it requires
reviewed local MetalLB/ingress-nginx chart packages and values instead of the online pinned manifests.

## Verification and troubleshooting

With Python/PyYAML/pytest, Helm and Bash installed, run `python -m pytest tests/ -q` **from the repository root** (`tests/` sits next to `containerized/`, not inside it).
Missing tools explicitly skip related tests; render passes are not container/cluster passes.
CI separately builds the real Compose matrix. See [acceptance and troubleshooting](../TRANSPORT_DEPLOYMENT.md#acceptance-and-troubleshooting)
for auth/TLS/SQL/PVC and frontend diagnosis. Single-instance upgrades briefly interrupt service.

Reinstalling over leftover local storage keeps old data: a retained `openan-postgres-pv`
with stale `pgdata` makes in-cluster SQL keep the OLD database passwords (the postgres
socket still connects, but TCP fails with `password authentication failed`). Answer yes
to "Remove persistent data" in `uninstall.sh` — it detects and cleans every OpenAN PV's
hostPath data — or manually remove `/data/openan-*` on the node. The wizard also warns
about leftover PVs before you configure storage.
