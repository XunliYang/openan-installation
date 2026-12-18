# OpenAN容器在线部署快速开始

English: [Quickstart](QUICKSTART.md) · [完整部署契约](../TRANSPORT_DEPLOYMENT.md)

本文档面向具备Kubernetes集群访问权限的集群运维/评估人员，适用于首次部署、在线快速评估阶段：通过一条交互式安装命令在线拉取应用镜像与固定版本的基础设施清单，最小化搭建一个可登录的OpenAN平台。面向生产环境与CI/CD自动化的完整部署（含网络、TLS、SQL、存储与安全基线）请遵循[完整部署契约](../TRANSPORT_DEPLOYMENT.md)。

## 前置条件

- 执行节点：一台可通过 `kubectl` 访问目标集群的运维工作机；执行用户：普通用户即可——向导自动安装工具到系统路径时会请求sudo；从源码构建镜像时需具备Docker守护进程权限（docker组）
- Linux或macOS，可访问互联网（应用镜像与固定版本的基础设施清单在线拉取）
- 可通过 `kubectl` 访问的Kubernetes集群（v1.25+）
- Helm 3.14+（3.14.2已验证，chart未使用更高版本特性）与python3
- 集群内SQL与运行时claim需要StorageClass——没有默认StorageClass时，可接受向导的本地hostPath回退（仅评估用途、单节点）
- 未经确认不安装任何主机工具：缺少kubectl/helm（以及Linux上源码构建所需的Docker）时，可在交互确认后用官方安装器自动安装；python3与Docker Desktop需手动安装
- 交互式向导从终端读取密钥（getpass），需在真实TTY中运行 `./install.sh`；CI/自动化请使用 `./install.sh --values` 并预先创建Secret

## 第1步：交互式安装

**预估耗时**：在线拉取基础设施清单与应用镜像并完成部署约需5~15分钟，具体时间与实际网络情况有关。

```bash
cd containerized/online-install
./install.sh
```

安装器按四个阶段编排（`./install.sh --help` 查看简要流程）。**预期成功回显**：安装器执行成功后打印「Install complete」横幅及「Platform: <scheme>://<host>/」访问地址；判断标准：出现该横幅即成功，否则按失败提示排查（可参见「验证与故障排查」节）。release与命名空间默认为 `openan`、不再交互询问（可用 `--release`/`--namespace` 覆盖）；从源码构建改为参数驱动（`--tag` 加 `--registry-release` 与 `--orchestration-release`，先 `docker login` 目标仓库），不再是提问。

- **[1/4] 预检**
  - 检查kubectl、helm、python3，确认集群可达，打印kubectl客户端版本及所用的release/命名空间。
  - 缺少kubectl/helm时可确认后自动安装（官方安装器，python3仍需手动）。

- **[2/4] 基础设施**
  - 同时检测到MetalLB与ingress-nginx时跳过。
  - 否则可安装固定版本的MetalLB v0.16.1与ingress-nginx controller-v1.15.1清单，随后在裸金属上提示输入MetalLB IP池（如 `192.168.1.200-192.168.1.250`，留空跳过）。

- **[3/4] 应用** —— 向导（configure.py）依次询问：
  - **组件** —— registry / orchestration / 两者。
  - **应用镜像tag** —— 必填无默认值：旧 `v1.0.0` 镜像与当前chart不兼容；可共用一个，也可为registry/orchestration/frontend分别指定。
  - **模型** —— 按对话式LLM答案生成并做连通性探测；每个组件还可选填 **embed/rerank模型**用于语义检索，orchestration另可选填 **A2A-T SDK协商模型** / 已有ConfigMap。
  - **签名** —— 自动演示 / 已有Secret。
  - **密码** —— 初始管理员密码（8+ 字符，含大小写/数字/特殊字符；选择部署orchestration时询问）与数据库密码（播种应用用户共用）。
  - **外部agent registry URL**（http(s)://...）—— 仅选择orchestration时额外询问。
  - **SQL托管方式** ——
    - *集群内*：后端菜单来自chart的 `database.backends` 数据（postgresql、mysql；chart新增后端即自动出现在菜单，向导零改动）；
    - *外部SQL*：类型/主机/端口；类型原样透传给服务——服务侧必须支持；库与用户需已存在。
  - **存储**（不询问）—— 自动选用集群默认StorageClass，没有时自动回退为节点固定的本地hostPath PV（单节点）。
  - **HTTPS入口**（不询问）—— 启用HTTPS时，向导自动探测对外入口：MetalLB池已分配VIP时用VIP（访问 `https://<VIP>/`），否则用首个节点IP（按下文NodePort方式切换后访问 `https://<节点-IP>:30443/`）。两个地址都会签入证书SAN，入口IP作为Ingress host（chart渲染catch-all规则——Kubernetes的rules[]拒绝IP主机）。基于域名的路由保留给生产环境的审核values。
  - **秘密处理** —— 秘密仅经kubectl stdin写入Kubernetes Secret；向导只生成非秘密的 `deployment.generated.json`，不覆盖已有values文件。向导创建的对象带统一的安装器所有权元数据（标签 `app.kubernetes.io/managed-by: openan-installer` 与注解 `openan.kubernetes.io/installer: online`）：运行时/数据库/管理员/凭证/TLS Secret在重跑时复用；Chart 根据规范 values 渲染模型 ConfigMap；选择 now 时创建新版本化的专用 LLM 密钥 Secret。向导之外创建的、或所有权冲突（包括属于其他 Helm release 的资源）的对象会被拒绝。旧 `openan-online-installer` 标签资源只能作为一次性 `migrate-legacy` 的输入，正常重跑不会采纳。
  - **中途失败？** 直接重跑向导即可：带统一所有权元数据的Secret/ConfigMap会被识别，普通凭证保留上次的值，LLM步骤决定是重建、保留还是清空LLM配置；向导之外创建的对象仍会被拒绝。向导重跑且 `deployment.generated.json` 已存在时，会询问是否重新生成（默认保留文件并打印 `--values` 重部署命令）。

#### 重跑时的 LLM 配置：now / keep / clear

重新运行 `./install.sh`（询问时同意重新生成 `deployment.generated.json`）。在 **第4步（LLM Configuration）** 选择：

- **now** —— 全新安装的默认选项（已有 release 默认 `keep`）。为每个启用的组件收集 chat、可选的 embed/rerank，以及 orchestration 可选的 A2A-T SDK 协商模型（A2AT）。它会创建新的专用版本化 Secret `<release>-rc-llm-keys-rev-<16 hex>` 与 `<release>-oc-llm-keys-rev-<16 hex>`（密钥为 `registry-llm-<capability>-api-key`、`orchestration-llm-<capability>-api-key` 以及专用的 A2AT 密钥 `orchestration-a2at-api-key`）。Chart 根据规范 values 渲染固定模型 ConfigMap `registry-center-models` / `orchestration-center-models`，新的 `registry.llmRevision` / `orchestration.llmRevision` 使受影响的 Deployment 滚动更新。修改模型/URL 或轮换 LLM API 密钥请使用 now —— 不要通过删除任何 Secret（包括运行时 Secret 或任何 LLM 密钥 Secret）来轮换 LLM 凭证。
- **keep** —— 保留现有 LLM 模型/URL、Secret 引用、`existingSecretKey`、A2AT 设置与 `llmRevision`；不创建新的 LLM Secret。需要已有规范 values（或 `migrate-legacy` handoff）。
- **clear** —— 显式渲染 Chart 占位模型（`your-chat-model` / 占位 URL），清空 LLM Secret 引用与 `llmRevision`，不创建 LLM Secret。全新安装选 clear 表示暂时跳过 LLM 配置（之后用 now 配置）。

支持的模型能力：registry 与 orchestration 均支持 chat、embed、rerank；orchestration 另支持 A2AT SDK 协商模型。embed/rerank 按组件可选，model/URL/key 均为空时干净禁用。A2AT 密钥使用 orchestration 版本化 Secret 内独立密钥 `orchestration-a2at-api-key`，与 chat/embed/rerank 密钥分离。

LLM 变更只影响 LLM Secret、Chart 渲染的模型 ConfigMap 以及 `llmRevision`/Deployment 滚动更新。运行时 Secret（`<release>-rc-runtime`、`<release>-oc-runtime`）、数据库/管理员/凭证/TLS Secret 会被复用且保持不变；替换或轮换 LLM 配置不会重新生成管理员密码、集成密钥、registry访问token、数据库凭证或TLS材料。

成功执行 Helm 升级后，安装器会将已被取代的版本化 LLM Secret 标记为 deprecated（弃用）而不是删除，以便 `helm rollback` 仍可引用它们。物理清理必须显式执行（见下文），清理后无法回滚到被清理资源对应的版本。

使用审核过的 `--values`/原生Helm部署时：自行创建专用密钥 Secret，配置规范的 `registry.llm.<capability>.model/url/existingSecret/existingSecretKey` 与 `orchestration.llm...`（或 `orchestration.a2atLlm.provider/model/baseUrl/existingSecret/existingSecretKey`；只要设置 `existingSecret` 就必须提供 `existingSecretKey`），让 Chart 渲染模型 ConfigMap；更新外部 models ConfigMap 或密钥 Secret 后修改 `registry.llmRevision` / `orchestration.llmRevision` 让 Pod 重新加载。`install.sh --values` 是非交互路径：只执行 lint 与 `helm upgrade --install`，不会运行向导、不会创建版本化 LLM Secret，也不会执行旧 LLM 版本退役。必须手动提供规范 values/Secret，并在退役版本时显式调用 cleanup。同样，`helm upgrade --reuse-values` 不会应用新的模型/URL/Secret/`llmRevision` 字段，除非显式提供完整的规范 LLM 配置块，而且它也不会退役旧版本。

#### 从旧安装器迁移（一次性）

在线与离线安装器共享同一 LLM 契约与统一所有权元数据。不支持降级或新旧安装器混用：升级到本版本后，不要再用旧安装脚本或旧 Chart 操作该 release，也不要降级回旧安装器。

旧安装器使用旧标签（`openan-online-installer` / `openan-offline-installer`）以及共享的旧 LLM Secret 布局（离线：`openan-llm-keys`，键如 `registry-chat` / `orch-chat`；在线：LLM 密钥存放在 `<release>-rc-runtime` / `<release>-oc-runtime`）。这些名称仅作为迁移输入；正常运行使用统一元数据与版本化 Secret，并拒绝运维人员创建或外部所有的资源。

先运行一次 `migrate-legacy`，并用 `--dry-run` 预审：

```bash
# 在线源码树（在线安装器）：
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer online \
  --helm-bin <helm> --dry-run
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer online \
  --helm-bin <helm> --handoff <path>

# 离线 bundle（在离线机器上执行；使用 bundle 内的 kubectl/helm）：
KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
  python3 <bundle>/scripts/lib/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer offline \
  --helm-bin <bundle>/deps/bin/helm-linux-<arch> --dry-run
KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
  python3 <bundle>/scripts/lib/llm_contract.py migrate-legacy \
  --namespace <namespace> --release <release> --installer offline \
  --helm-bin <bundle>/deps/bin/helm-linux-<arch> --handoff <path>
```

必需参数：`--namespace`、`--release`、`--installer online|offline`、`--helm-bin <helm>`（默认 `helm`）、`--dry-run`，以及 apply 模式的 `--handoff <path>`。`KUBECTL_BIN` 指定共享模块使用的 kubectl（离线 `install.sh` 会自动导出其解析到的内置 kubectl；上面独立命令显式设置）。handoff 文件是不含秘密的 JSON，权限为 0600；在 POSIX 上加载已存在的 handoff 要求权限严格为 0600（`chmod 600 <path>`）。该命令会创建新的版本化 Secret、接管旧标签安装器资源（将旧共享 LLM Secret/模型 ConfigMap 标记为 deprecated）并写出 handoff；它拒绝 Helm 所有权冲突——此类冲突应通过 Helm 处理，不要删除运维人员资源。

随后重跑安装器并选择 **keep**：

- 在线：`./install.sh --llm-handoff <path>`（或 `LLM_HANDOFF_FILE=<path> ./install.sh`），在 LLM 步骤选择 **keep**。该参数/环境变量仅交互模式生效；`--values` 会忽略它们。
- 离线：在 `config.env` 中设置 `LLM_HANDOFF_FILE=<path>` 与 `LLM_MODE="keep"`（或在已有 release 且未填写任何 LLM 模型字段时省略 `LLM_MODE`），然后运行 `scripts/install.sh --config config.env`。升级成功后安装器会清除持久化的 `LLM_HANDOFF_FILE`，此后以 Helm 中的规范 values 为准。若规范 Helm values 已存在则忽略 handoff；`configure`/`clear` 模式也忽略 handoff。

#### 显式清理 deprecated 资源

被取代的版本化 LLM Secret 与已接管为 deprecated 的旧模型 ConfigMap 在 Helm 升级成功后仍会保留，以支持 `helm rollback` 回滚到旧版本。正常安装/重跑不会删除它们。只能通过显式 cleanup 命令删除（先用 `--dry-run` 预览）：

```bash
# 在线源码树：
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py cleanup \
  --namespace <namespace> --release <release> --installer online --dry-run
KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py cleanup \
  --namespace <namespace> --release <release> --installer online

# 离线 bundle：
KUBECTL_BIN=<bundle>/deps/bin/kubectl-linux-<arch> \
  python3 <bundle>/scripts/lib/llm_contract.py cleanup \
  --namespace <namespace> --release <release> --installer offline --dry-run

# `cleanup-legacy` 是参数相同的别名子命令。
```

cleanup 只删除匹配所选安装器与 `--release`、带统一所有权的 deprecated Secret/ConfigMap，并拒绝外部/运维人员所有资源。其目标为规范版本化 LLM Secret `<release>-<rc|oc>-llm-keys-rev-<16 hex>`、旧 `<release>-llm-keys`、仅当 release 为 `openan` 时才处理的已知无前缀默认旧 Secret `openan-llm-keys`，以及带 release 前缀的 deprecated ConfigMap `<release>-...`。无前缀的旧模型 ConfigMap（`registry-center-models` / `orchestration-center-models`）无法归属到具体 release，会告警跳过并留待手工清理。当前版本的活跃资源不会被改动。**cleanup 会禁用回滚到已清理版本**：一旦 deprecated Secret/ConfigMap 被删除，`helm rollback` 到引用它的版本时无法恢复该资源。`uninstall.sh` 会以仅告警的失败语义调用 cleanup；失败只打印告警，可重新执行 cleanup。

- **[4/4] 部署**
  - 先打印非秘密的部署汇总（release/命名空间、组件、镜像tag、SQL、存储、模型、签名、Ingress host），确认后才执行 `helm upgrade --install --wait`。
  - 取消部署会保留生成的values与向导已创建的Secret/ConfigMap（向导非事务性，可用 `--values` 复用重部署）。
  - 选择部署orchestration时，还会询问是否在orchestration-center Pod内启动 **Agent示例服务**（演示用agent）：通过 `kubectl exec` 运行 `samples/start_agents_server.py`，健康检查端口8903，日志位于 `/tmp/agents-server.log`（回答no跳过；它仅为演示便利，不是chart资源，Pod重启后不保留）。
  - 使用向导中配置的管理员账户登录。

## 第2步：验证部署

```bash
kubectl -n openan get pods,svc,ingress
```

- Pod：`registry-center-*`、`orchestration-center-*`、`openan-frontend-*`（集群内SQL另有 `openan-postgres-0`）应达到 `Running`。
- Service：`openan-frontend`（NodePort）、`registry-center`、`orchestration-center`、`openan-postgres`。
- Ingress：`openan-frontend-ingress`、`openan-orchestration-ingress`、`openan-registry-ingress`，`ADDRESS` 列显示负载均衡地址。

## 第3步：访问平台

优先使用负载均衡IP：

```bash
kubectl -n ingress-nginx get svc ingress-nginx-controller   # EXTERNAL-IP
```

未启用HTTPS时访问 `http://<EXTERNAL-IP>/`；启用HTTPS后访问 `https://<EXTERNAL-IP>/`（入口IP由向导自动探测并签入证书）。没有负载均衡IP时，安装器打印NodePort回退地址——启用HTTPS时证书已包含节点IP，把ingress-nginx切到NodePort后 `https://<节点-IP>:30443/` 即可通过校验：没有负载均衡IP时，安装器打印NodePort回退地址：

```bash
NODE_PORT=$(kubectl -n openan get svc openan-frontend -o jsonpath='{.spec.ports[0].nodePort}')
NODE_IP=$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
echo "http://${NODE_IP}:${NODE_PORT}/"
```

使用向导中配置的管理员账户登录：默认管理员用户名为 `admin`（OC播种的初始管理员账号），密码为向导中设置的初始管理员密码；登录后请在Web界面修改密码，再调用API。

### 没有MetalLB？用 ingress-nginx + NodePort 共享节点IP

申请不到可路由IP段时，在第 [2/4] 阶段跳过MetalLB IP池，让全部流量经单一Ingress边缘从既有节点IP进入，按路径分发到后端（服务保持ClusterIP）：

```bash
kubectl -n ingress-nginx patch svc ingress-nginx-controller --type json -p '[
  {"op":"replace","path":"/spec/type","value":"NodePort"},
  {"op":"add","path":"/spec/ports/0/nodePort","value":30080},
  {"op":"add","path":"/spec/ports/1/nodePort","value":30443},
  {"op":"replace","path":"/spec/externalTrafficPolicy","value":"Cluster"}]'

# 防火墙放行 30080/tcp（公共TLS入口另加 30443/tcp），然后访问：
#   http://<任意节点IP>:30080/
```

快速测试或内部开发拿不到可路由IP段时，优先本方案或NodePort回退，不要在无二层支持的网段强行配置MetalLB L2模式。

## HTTPS部署

1. **先配置MetalLB IP池**：必须存在可路由的IP段（即第 [2/4] 阶段提供的同一IPAddressPool），Ingress才能获得稳定IP；将DNS或 `/etc/hosts` 记录指向该IP。
2. **生成证书**（使用仓内独立工具；仅依赖Python `cryptography` 库，无需源码检出）：

   ```bash
   pip install cryptography    # 一次性，安装在运行工具的机器上
   python3 tool/gen_certs.py \
       --out ./certs --namespace openan \
       --ingress-host openan.example.com [--ingress-ip <LB-IP> ...]
   # 输出目录树：
   #   certs/ca/{ca.cer, ca_key.pem, cert_pwd}
   #   certs/registry-center/{server.cer, server_key.pem, trust.cer, cert_pwd}
   #   certs/orchestration-center/{server.cer, server_key.pem, trust.cer, cert_pwd}
   #   certs/ingress/{tls.crt, tls.key, trust.cer}
   ```

   `--ingress-ip` 可重复指定 —— 把客户端会访问的地址都签进去（MetalLB VIP、NodePort场景的节点IP）。纯IP入口（直连 `https://<IP>`）则去掉 `--ingress-host`，仅传 `--ingress-ip <IP>`（默认的 `openan.test` 只是占位）。

3. **创建证书Secret**：

   ```bash
   kubectl create namespace openan 2>/dev/null || true
   kubectl -n openan create secret tls openan-tls \
       --cert=certs/ingress/tls.crt --key=certs/ingress/tls.key
   # 集群内服务 TLS 还需：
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

4. **在values中启用**：`ingress.host: openan.example.com`（纯IP入口则填IP，直连 `https://<IP>`），以及 `ingress.tls.enabled: true`、`ingress.tls.secretName: openan-tls`；开启集群内服务TLS时再加 `registry.tls.existingSecret: openan-rc-tls` / `orchestration.tls.existingSecret: openan-oc-tls`。
5. **ingress-nginx默认证书**（可选，服务于未匹配的host）：在 `ingress-nginx` 命名空间创建Secret，并为控制器设置参数 `--default-ssl-certificate=ingress-nginx/<secret>`：

   ```bash
   kubectl -n ingress-nginx create secret tls default-tls --cert=tls.crt --key=tls.key
   kubectl -n ingress-nginx patch deployment ingress-nginx-controller --type=json \
       -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--default-ssl-certificate=ingress-nginx/default-tls"}]'
   ```

6. **集群内服务TLS / mTLS**：参见[完整部署契约](../TRANSPORT_DEPLOYMENT.md)。

## 自动化 / 生产（原生Helm）

**预估耗时**：在线拉取基础设施清单与应用镜像并完成部署约需5~15分钟，具体时间与实际网络情况有关。

按部署契约准备Kubernetes、Helm、Ingress/存储、SQL数据库以及模型/凭据/PKI引用。
复制 [deployment.yaml.example](deployment.yaml.example)，填写全部镜像tag与非密钥字段：

```bash
helm lint openan-chart --namespace openan -f deployment.yaml
helm template openan openan-chart --namespace openan -f deployment.yaml > rendered.yaml
helm upgrade --install openan openan-chart --namespace openan --create-namespace -f deployment.yaml --wait --timeout 10m
```

判断标准：`helm lint` 无Error输出即为通过；`helm upgrade --install --wait` 返回0且Pod全部Ready为部署成功；失败时查看helm报错信息，并按「验证与故障排查」节处理。

namespace必须与values一致。不要把密钥写入values/--set；若刻意使用遗留内联字段，渲染输出可能包含密钥，须妥善保护。在真实公网入口验收API，而非仅探测。

`install.sh --values` 是面向已准备环境与CI的非交互变体
（`--skip-build` / `--skip-infra` / `--values ...` / `--release` / `--namespace`）；其基础设施阶段要求运维审核的本地MetalLB/ingress-nginx Chart包与values，而非在线固定版本清单。

## 验证与故障排查

安装Python/PyYAML/pytest、Helm与Bash后，在**仓库根目录**执行 `python -m pytest tests/ -q`（tests/ 与containerized/ 同级，不在其内部）。
缺少工具会明确跳过相关测试；渲染通过不等于容器/集群验收。
CI单独构建真实Compose矩阵。认证/TLS/SQL/PVC与前端诊断见[验收与故障排查](../TRANSPORT_DEPLOYMENT.md#acceptance-and-troubleshooting)。单实例升级会短暂中断服务。

在残留的本地存储上重装会保留旧数据：`openan-postgres-pv` 中残留的旧 `pgdata` 会让集群内SQL
沿用旧数据库密码（postgres socket仍可连接，但TCP报 `password authentication failed`）。请在
`uninstall.sh` 中对 "Remove persistent data" 回答yes——它会检测并清理所有OpenAN PV的hostPath
数据——或手工删除节点上的 `/data/openan-*`。向导在配置存储前也会提示检测到的残留PV。
