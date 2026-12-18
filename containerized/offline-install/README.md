# OpenAN Offline Installation (Kubernetes)

> **Offline-install line.** The offline Kubernetes chart and installer are maintained on this line: they carry their own templates and implement the account (OC admin seeding), model (full models.yaml mount) and frontend (openan-portal) contracts for offline deployments. See [QUICKSTART.md](QUICKSTART.md) and the [deployment contract](../TRANSPORT_DEPLOYMENT.md).


Containerized, fully offline installation of the OpenAN platform on
an existing Kubernetes cluster. Nothing here touches the internet at install
time, and nothing modifies the OS or the container runtime — anything that must
be changed on a node is reported as a manual step (see
[docs/DEPENDENCIES.md](docs/DEPENDENCIES.md)).

> Docker Compose (single host, no Kubernetes) lives in the sibling directory
> [`containerized/offline-install-compose/`](../offline-install-compose).

## Topology

- 2 × `registry-center`, 2 × `orchestration-center`, 2 × `openan-frontend`
  (openan-portal by default; `FRONTEND_TYPE` selects the unified entry),
  1 × database (MySQL 8.4.3 by default, or PostgreSQL when
  `DB_TYPE=postgresql`).
- One `ingress-nginx` entry point behind a MetalLB LoadBalancer IP.
- Images come from an **in-cluster private registry** (NodePort `30500`, plain
  HTTP) populated from the bundle.

The bundle is **per-architecture**: every image ships as
`images/<component>-<arch>.tar`, so each node only ever imports its own
architecture; a multi-arch manifest list is built in the registry so a single
tag serves both amd64 and arm64 nodes. See [Image packaging](#image-packaging).

## Prerequisites

A running Kubernetes cluster (kubeadm, v1.33+; v1.33 verified in the field). Building the cluster itself is
out of scope — see [docs/KUBEADM_CLUSTER.md](docs/KUBEADM_CLUSTER.md).

## Build the bundle (internet-connected machine)

Requires Linux + Docker with buildx. To build for a foreign architecture
(e.g. amd64 images on an arm64 host), install QEMU user-mode emulation once:
`docker run --rm --privileged tonistiigi/binfmt --install amd64` (see
[QUICKSTART.md](QUICKSTART.md#building-from-source-on-an-arm64-or-amd64-host)).

```bash
cd build
./build-offline.sh --tag v1.0.0 --app-source pull
```

Application image sources (`--app-source`):

| value | meaning |
|---|---|
| `pull` | `docker pull` the app images (registry-center, orchestration-center, workflow-designer, openan-portal) from `--app-registry` (default `ghcr.io/project-openan`) |
| `build` | build them from local source (`--registry-src`, `--orchestration-src`; portal is pull-only) |
| `tars` | reuse pre-built tars (`--app-tars-dir`) |

Everything else (PostgreSQL / MySQL, registry:2, ingress-nginx, MetalLB, helm,
kubectl, crane) is pinned and downloaded automatically. The result is
`build/dist/openan-offline-<tag>/` plus a `openan-offline-<tag>.tar.gz`.

## Install on an offline machine

```bash
tar -xzf openan-offline-v1.0.0.tar.gz
cd openan-offline-v1.0.0
cp config.env.example config.env
chmod 600 config.env   # contains passwords/API keys; secret-bearing configs must be 0600
vi config.env

scripts/check-env.sh --config config.env
sudo scripts/install.sh --config config.env
```

`config.env` is documented inline. Interactive use is also supported: run
`install.sh` with no arguments and it will prompt, then write `config.env` for
you. `config.env.example` documents the full LLM keys
(`REGISTRY_{CHAT,EMBED,RERANK}_*`, `ORCH_{CHAT,EMBED,RERANK}_*`,
`ORCH_A2AT_*`), `LLM_MODE=configure|keep|clear`, and `LLM_HANDOFF_FILE` for
one-time legacy migration (see
[Re-running, changing configuration and uninstalling](#re-running-changing-configuration-and-uninstalling)).

## Database selection

`DB_TYPE` in `config.env` selects the database backend. The type space is
**open by design** (issue #36): the installers and charts enumerate no
database types as an architectural limit — bundled backends are a data
table (`database.backends`), external backends pass through to the services
with zero chart changes. What ships today:

| `DB_TYPE` | Mode | Bundled image |
|---|---|---|
| `mysql` (default) | bundled (in-cluster) | `mysql:8.4.3` |
| `postgresql` | bundled (in-cluster) | `postgres:15-alpine` |
| any other lowercase value (e.g. `gauss`) | **external** — none | — requires `DB_HOST` + `DB_PORT` |

Bundled types render from the chart's `database.backends` descriptor table
(one generic workload/storage template pair); external types deploy no
database workload at all and the type reaches the services verbatim
(`PERSISTENCE_MODE`) — the services must support it (registry-center:
file, sqlite, postgresql, gauss, mysql; orchestration-center currently:
file, postgresql, mysql).

When `mysql` is selected (the default) the installer deploys a single
`openan-mysql` StatefulSet (hostPath fallback `/data/openan-mysql`), creates
the same two databases, and points both applications at it
(`PERSISTENCE_MODE=mysql`).
> **Note:** MySQL mode in orchestration-center requires an application version
> that implements the MySQL persistence handler; verify your image supports it
> before selecting `DB_TYPE=mysql`.

## What the installer does

1. **Checks** the environment (`scripts/check-env.sh`) and aborts on unmet
   prerequisites.
2. Bootstraps an **in-cluster registry** (`registry:2`, pinned to `REGISTRY_NODE`,
   data in `/data/openan-registry`).
3. **Pushes** every bundle image to the registry and stitches a **multi-arch
   manifest list** per component with the bundled `crane`, so a single tag
   serves both amd64 and arm64 nodes.
4. Installs **MetalLB** (optional) and **ingress-nginx** offline.
5. **Generates TLS certificates** by default (`tool/gen_certs_offline.py`, openssl):
   a CA plus per-service certs stored as Secrets; the ingress verifies
   backend certificates against the shared CA, and OC verifies the registry's
   certificate on its outbound connection. Operator-provided Secrets are
   supported (`RC_TLS_SECRET` / `OC_TLS_SECRET` / `INGRESS_CLIENT_SECRET`,
  optional `REGISTRY_CLIENT_SECRET`). Database/admin credentials and generated
  TLS certificates are created as unified installer-owned Secrets
  (`openan-db-credentials`, `openan-admin`, `openan-*` TLS Secrets). LLM API
  keys go into revisioned dedicated Secrets
  (`<release>-rc-llm-keys-rev-<16 hex>` / `<release>-oc-llm-keys-rev-<16 hex>`)
  when `LLM_MODE=configure`, while the Chart renders fixed model ConfigMaps
  `registry-center-models` / `orchestration-center-models` from canonical values. Credentials are never inlined
  into the values file.
6. Deploys the chart with `helm upgrade --install` and a generated values
   file — a fresh cluster gets a plain install, an existing release is
   upgraded in place (see below).
7. **Self-checks**: pods ready, registry catalog reachable, API smoke tests.

## Re-running, changing configuration and uninstalling

The installer is idempotent: existing infrastructure and non-LLM Secrets are
reused. When the Helm release `openan` already exists, re-running
`scripts/install.sh` **upgrades it in place** (`helm upgrade --install` with
the values regenerated from the current answers) — no `uninstall.sh` needed,
PVCs and Helm revision history are preserved.

**Changing the configuration after installation** — pick the flow that fits:

```bash
# A. Change config.env and re-run the installer (regenerates config.values.yaml)
vi config.env                       # e.g. image tags, INGRESS_HOST, replicas, LLM_MODE/keys
sudo scripts/install.sh --config config.env

# B. One-field change applied directly with Helm (everything else kept)
helm upgrade openan ./chart -n openan --reuse-values --set https.enabled=false
```

Things to know about flow A:

- **Non-LLM credentials are reused, not rotated.** `DB_PASSWORD`,
  `OC_ADMIN_PASSWORD` and TLS Secrets land in Secrets once; changing them in
  `config.env` does *not* update an existing Secret. Rotate a specific non-LLM
  credential by deleting that Secret, then re-run:

  ```bash
  kubectl -n openan delete secret openan-db-credentials   # also openan-admin / TLS Secrets
  ```

  Never delete LLM Secrets to rotate LLM credentials; use the typed LLM keys
  and `LLM_MODE=configure` below.

- **LLM configuration is versioned and explicit.** `config.env.example`
  exposes the full LLM capabilities (chat, embed and rerank per component,
  plus orchestration-only A2AT) as
  `REGISTRY_{CHAT,EMBED,RERANK}_{MODEL,URL,APIKEY}`,
  `ORCH_{CHAT,EMBED,RERANK}_{MODEL,URL,APIKEY}`,
  `ORCH_A2AT_{MODEL,BASE_URL,APIKEY}`, and `LLM_MODE=configure|keep|clear`.
  When `LLM_MODE` is empty: any LLM model field selects `configure`; otherwise
  an existing release selects `keep` and a fresh install selects `clear`.
  `keep` requires an existing Helm release with canonical previous values or a
  `migrate-legacy` handoff; a legacy release without a handoff fails with
  migrate-legacy guidance. There is no legacy
  `LLM_*_MODEL` / `LLM_*_URL` environment source; the Chart renders
  `models.yaml` from canonical values. Keep `config.env` at mode 0600;
  secret-bearing configs with wider permissions are refused.

  - `configure` creates new dedicated revisioned Secrets
    `<release>-rc-llm-keys-rev-<16 hex>` /
    `<release>-oc-llm-keys-rev-<16 hex>` (keys
    `registry-llm-<capability>-api-key`,
    `orchestration-llm-<capability>-api-key`, dedicated A2AT key
    `orchestration-a2at-api-key`), the Chart renders fixed model ConfigMaps
    `registry-center-models` / `orchestration-center-models`, and new `registry.llmRevision` /
    `orchestration.llmRevision` values roll the enabled Deployments. Database/
    admin/credential/TLS Secrets and runtime PVCs are untouched; rotating LLM
    keys does not regenerate other credentials.
  - `keep` preserves model/URL values, secret refs/`existingSecretKey`, A2AT
    settings and `llmRevision`, and creates no LLM Secret. Requires an existing
    Helm release with canonical previous values or a `migrate-legacy` handoff.
  - `clear` explicitly renders Chart placeholders (`your-chat-model` /
    placeholder URL) and removes LLM Secret refs/revisions, creating no LLM
    Secret.

- **Superseded resources are retained for rollback; cleanup is explicit.**
  After a successful upgrade, superseded revisioned LLM Secrets and adopted
  legacy model ConfigMaps are marked deprecated, not deleted, so `helm rollback`
  can restore earlier revisions. Explicit cleanup:

  ```bash
  KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
    python3 scripts/lib/llm_contract.py cleanup \
    --namespace openan --release openan --installer offline --dry-run
  KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
    python3 scripts/lib/llm_contract.py cleanup \
    --namespace openan --release openan --installer offline
  # `cleanup-legacy` is an alias with the same arguments.
  ```

  Cleanup deletes only deprecated installer-owned resources for that installer
  and `--release`; ownership is checked and foreign/operator-owned resources
  are refused. It targets canonical revisioned LLM Secrets
  `<release>-<rc|oc>-llm-keys-rev-<16 hex>`, legacy `<release>-llm-keys`, the
  known unprefixed default legacy secret `openan-llm-keys` only for release
  `openan`, and release-prefixed deprecated ConfigMaps `<release>-...`.
  Unprefixed legacy model ConfigMaps (`registry-center-models` /
  `orchestration-center-models`) are not attributable to a release and are
  skipped with a warning for manual cleanup. Active resources are untouched.
  **Cleanup disables rollback to cleaned revisions**: once a deprecated
  Secret/ConfigMap is deleted, `helm rollback` to a revision referencing it
  cannot restore it.

- **Legacy migration is one-time; there is no downgrade or mixed old/new
  installer support.** Old offline installers used
  `openan-offline-installer` labels and a shared `openan-llm-keys` Secret with
  keys such as `registry-chat` / `orch-chat`; those names are migration inputs
  only. Run from the unpacked bundle (or use
  `containerized/common/llm_contract.py` from the source tree):

  ```bash
  KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
    python3 scripts/lib/llm_contract.py migrate-legacy \
    --namespace openan --release openan --installer offline \
    --helm-bin <bundle>/deps/bin/helm-linux-<arch> --dry-run
  KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
    python3 scripts/lib/llm_contract.py migrate-legacy \
    --namespace openan --release openan --installer offline \
    --helm-bin <bundle>/deps/bin/helm-linux-<arch> --handoff <path>
  ```

  Required flags: `--namespace`, `--release`, `--installer online|offline`,
  `--helm-bin <helm>`, `--dry-run`, and `--handoff <path>` (apply mode).
  `KUBECTL_BIN` selects kubectl for the shared module; the offline installer
  exports its resolved bundled kubectl, but standalone commands must set it.
  The handoff is non-secret JSON with mode 0600. Then set
  `LLM_HANDOFF_FILE=<path>` in `config.env` and choose `LLM_MODE="keep"` (or
  omit `LLM_MODE` with no model fields on an existing release) and rerun
  `scripts/install.sh --config config.env`. The installer clears the persisted
  `LLM_HANDOFF_FILE` after a successful upgrade; current canonical Helm values
  take precedence when already present, and the handoff is ignored for
  `configure`/`clear`.

- **New image tags must also be in the registry.** Re-running the installer
  re-pushes every image from `images/`, so a new bundle version upgrades the
  deployed version end to end; with flow B, push the image first
  (`scripts/push-images.sh`) or `IfNotPresent` keeps the old one running.

**Inspecting the deployed state** — the installer never writes rendered
manifests to disk; Helm keeps them in the release history, which is the source
of truth for what is running:

```bash
helm get values openan -n openan      # values the release was last deployed with
helm get manifest openan -n openan     # fully rendered Kubernetes manifests
helm history openan -n openan         # revision history (upgrade keeps it)
helm rollback openan <rev> -n openan   # undo a failed or unwanted upgrade
```

`helm get manifest` is the rendered chart output after values and templates
were applied — exactly what is running. Add `--revision N` to inspect an older
revision; the output is plain YAML, so it can be diffed between revisions for
audits or troubleshooting.

`scripts/uninstall.sh` removes the release, the in-cluster registry, optionally
the persistent volumes and the namespace. It also invokes
`llm_contract.py cleanup --installer offline` (warning-only) to remove
deprecated installer-owned Secrets/ConfigMaps; explicit cleanup deletes
deprecated resources and disables rollback to cleaned revisions. It never edits
`containerd`; the insecure-registry reminder is printed for you to apply
manually.

## Image packaging

`docker save` cannot hold two architectures in one archive, so each component
ships as one tar per architecture:

```
images/registry-center-amd64.tar
images/registry-center-arm64.tar
images/...
```

`scripts/push-images.sh` pushes both variants under side tags and then creates
the real tag as a manifest list. `deps/infra-images.list` records the exact
registry-relative reference of each infrastructure image.

## Layout

```
offline-install/
├── chart/            Helm chart (offline copy; postgres/mysql image + node-pinned PV)
├── build/            build-offline.sh (runs on the internet build machine)
├── scripts/          check-env.sh, install.sh, push-images.sh, uninstall.sh,
│                     lib/common.sh
├── docs/             DEPENDENCIES.md, KUBEADM_CLUSTER.md
├── config.env.example
├── QUICKSTART.md
└── README.md
```

## Documentation

- [QUICKSTART.md](QUICKSTART.md) — end-to-end flow: build → transfer → install
- [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) — what you must provide manually
- [docs/KUBEADM_CLUSTER.md](docs/KUBEADM_CLUSTER.md) — building the Kubernetes
  cluster itself (offline)
