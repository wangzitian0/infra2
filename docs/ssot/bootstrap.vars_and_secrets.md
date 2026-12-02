# 变量与密钥管理 SSOT

> **SSOT Key**: `bootstrap.vars_and_secrets`
> **核心定义**: 三层环境变量体系（对应 Dokploy Project/Environment/Service），无本地存储，远端优先。

---

## 1. SSOT 来源（按凭证类型区分）

> [!IMPORTANT]
> **本地不存储**环境变量和密钥，直接从远端读写。

### 1.1 三种凭证类型 (Credential Types)

CLI 命令 `invoke env.*` 和 `get_secrets()` 函数通过 `--type` 参数区分凭证类型：

| Type | 存储后端 | 路径格式 | 用途 |
|------|----------|----------|------|
| `bootstrap` | 1Password | `{project}/{service}` | Bootstrap 项目的凭证（无 env 层） |
| `root_vars` | 1Password | `{project}/{env}/{service}` | 非 bootstrap 项目的 superadmin 密码 |
| `app_vars` | Vault | `secret/data/{project}/{env}/{service}` | 应用变量（**默认**，vault-agent 消费） |

**核心原则**：
- **不指定 `--type`** → 默认 `app_vars` → **Vault**（最安全）
- 要写 1Password 必须**显式声明** `--type=bootstrap` 或 `--type=root_vars`

### 1.2 按项目区分（简化视图）

| 项目 | 环境变量 SSOT | 密钥 SSOT |
|-----|--------------|-----------| 
| `bootstrap` | 1Password (`type=bootstrap`) | 1Password (`type=bootstrap`) |
| `platform` / 其他 | Dokploy | Vault (`type=app_vars`, 默认) |

### 1.3 密钥分类规则

**Web UI 密码** → 1Password（人工访问，`type=root_vars`）
- 用于浏览器登录、手动操作
- 例如：Dokploy admin 密码、Authentik admin 密码
- 存储在 1Password 便于 1Password 浏览器插件自动填充

**机器读密码** → Vault（自动化访问，`type=app_vars` 或省略）
- 用于服务间通信、API 调用、数据库连接
- 例如：数据库密码、Redis 密码、Service Token
- 存储在 Vault 便于 vault-agent 自动拉取

**Bootstrap 凭证** → 1Password（`type=bootstrap`）
- Bootstrap 阶段全部在 1Password（因为 Vault 尚未部署）
- 路径无 env 层：`{project}/{service}`


### 1.4 凭证同步方向（1Password ↔ Vault）——由 manifest 的 source 决定

每个服务读到的每个变量都在它的 manifest（`env.manifest.json` / app 的 `required-env.generated.json`，
contract v2）里声明一个 **source class**；部署时 `Deployer.apply_secret_supply`
（`common/security/supply.py`，经 `common/security/backends.py` `SecretsResolver`）按声明把 store 填齐——
**Vault 只有这一个写入者，没有人手工往 Vault 里敲值。**

> Each stack keeps its baseline manifest in `env.manifest.json`. At deploy time the receiver fetches the App release manifest from the deployed release commit and renders the Vault Agent template dynamically (`VAULT_SECRETS_TEMPLATE`, #1320). See §1.5 and §1.6.

| source | 谁产生 | 同步方向 | 何时 | 示例 |
|--------|--------|---------|------|------|
| `bootstrap` | 人（装机前） | 只在 1Password `bootstrap/<service>` | 手动一次 | Dokploy API key、`op` service-account token |
| `human` | 人去外部系统申请/填写 | 1Password `{project}/{env}/{service}`（`scope: project` 时为 `{project}/shared/{service}`）→ Vault | **每次部署自动**，值不同才写 | 飞书 `FEISHU_*`、Twelve Data / OpenFIGI key、`SEC_USER_AGENT` |
| `runtime` | 机器生成 | 只在 Vault；缺失时**部署时生成一次** | 每次部署自动 | DB / Redis 口令、`SECRET_KEY`、心跳 token |
| `runtime` + `mirror_to_1password` | 机器生成、人偶尔要用 | Vault → 1Password | **每次部署自动**（取代旧 §3.5 的手动步骤） | admin `bootstrap_password`、要贴进 Worker 的心跳 token |
| `release` / `decision` | 部署流程 / 治理审批 | 注入部署 env，不进 store | 每次部署 | `GIT_COMMIT_SHA`、`governance/approvals/<env>.yaml` 里的批准 |
| `code` | compose / manifest 默认值 | 不进 store | — | `PROBE_POSTGRES_USER`、`FEISHU_API_BASE` |

**部署时的规则**（`common/security/supply.py::apply_secret_supply`）：

1. `human`：从 1Password 复制到 Vault（值相同不写）；1Password **不可达**时按 Vault 现有值部署并留 note（#625），只有 Vault 也缺必填值才让部署失败。
2. `runtime`：Vault 没有的生成一次；标了 `mirror_to_1password` 的回写 1Password。
3. 任一值变化 → 重启该服务的 vault-agent 与 app 容器，让渲染文件和读它的进程一致。
4. 仍缺的必填键**按名字**报错并阻止部署；`empty_ok` 的键不阻止。

**每日核对**：`tools/secrets_reconcile.py`（ops-checks `27 8 * * *`，在 iac-runner 容器内跑，
`tools/secrets_reconcile_check.py` 经 SSH 取回结论）把每个 service × env 的 Vault 路径和
manifest / 1Password 比对（missing / empty / unclassified / stale，**只报名字**），同时读
Cloudflare 免费额度（KV 写入 1,000/天等；以昨日判定，并附 `cloudflare.kv.write` 近 7 日 + 今日至今的逐日趋势，
超额时趋势随告警一起发出）；有确认的发现才发飞书。

**存储卫生**：一个服务的 Vault 路径只允许存两类值——(1) 它的 Vault Agent 模板会渲染进容器的
值（manifest 里 `human` / `runtime` 的 store-backed 字段），(2) 运维任务直接读、且**故意不渲染**
进容器的值（`common/security/registry.py` 的 `Service.store_only_keys`，每条都写明读它的代码）。
其余都是孤儿：退役代码路径写下的、或已经搬进 compose 的配置。孤儿危险在于它看起来仍然权威——
finance_report 生产库里留着应用早已不读的 `PRIMARY_MODEL`，模板停止渲染它的那天，Dokploy 里的
陈旧副本顶替了上去（#649）。

`python3 -m common.security.secrets_prune` 列出每个 service × env 的孤儿（只报名字），`--apply` 用不含孤儿
的文档整份重写该路径（KV v2 没有按键删除；用的是 create/update，不需要 `delete` 权限，旧版本留在
Vault 历史里，`vault kv rollback` 可回退）。**不要**手工 `env.set` 清理。

> **为什么 iac-runner 需要 `OP_SERVICE_ACCOUNT_TOKEN`**
> iac-runner 自身读写 Vault 走 AppRole（Dokploy 注入的 `VAULT_ROLE_ID` / `VAULT_SECRET_ID`）。
> 它需要 `op` 的原因只有一个：部署时的 supply 要读 1Password 里的 `human` 值、回写 `mirror_to_1password`
> 的值。**新增服务不要再想"写哪个库"**——在 manifest 里给字段声明正确的 source，其余由 supply 完成。
> 手工 `env.set` 进 Vault 只剩 break-glass（§5）。

---

### 1.5 模板由 manifest 生成（infra2-sdk contract v2）

每个服务的 `secrets.ctmpl` 与 `vault-policy.hcl` 不再手写，而是由 `common/security/secrets_render.py`
从环境 manifest 生成。`x-infra2` 栈（`compose.yaml` 带 `x-infra2`，例如 `platform/30.todo`）
在 git 里只保留 `vault-policy.hcl`：部署时渲染模板，并把模板和 `vault-agent.hcl` 编译进 sidecar
（`common/deploy/compose_compile.py`）。

Each service keeps its baseline manifest in `env.manifest.json` in its stack directory. Vendored App manifest copies under `contracts/` are forbidden (#1320); `harness/repos.yaml` declares each App's `release_tag`. `tools/fetch_app_manifests.py` guards against vendored App manifests reappearing under `contracts/`.

manifest 里每个变量都声明了"谁产生它"
（`human` / `runtime` / `release` / `decision` / `code`），模板只渲染 `human`、`runtime`、
`provided_by`、`composed_from` 四类；`code` 类默认值留在应用里，`release` / `decision` 由部署
写进 compose 环境，不进 Vault。`empty_ok` 的变量在 Vault 没有值时整行省略，模板里不再出现
`{{ else }}""`。`common/tests/test_secrets_render.py` 断言提交的文件与生成结果一致；改 manifest 后
运行 `uv run python -m common.security.secrets_render --write`。iac-runner 的 policy 是写身份（跨项目
create/update），不由 manifest 描述，仍然手写。app 栈（truealpha app / data_engine / preview，finance_report app / preview）也已迁移：
模板里原来的环境默认值（S3 端点、限流阈值、Prefect 与 OTel 地址等）改由 compose 文件与
Deployer 的 `compose_env_overrides` 提供，manifest 只描述"谁产生这个值"。
`tools/validate_required_env.py` 随之退役，一致性由生成测试保证。

### 1.6 Render the App Vault template from the deployed release manifest (#1320)

At deploy time, the receiver fetches the upstream App release manifests (`APP_UPSTREAM_MANIFESTS` in `common/deploy/app_contract.py`) at `source_sha` and merges their Vault-backed fields (`human`, `runtime`, `composed_from`) with the stack baseline `env.manifest.json` at `iac_ref`. It renders the Vault Agent template for the deployed release and passes it to the stack `vault-agent` container via `VAULT_SECRETS_TEMPLATE`.

1. A release of contract version 2 that adds or tightens a Vault variable (`human` or `runtime`, such as `SEC_USER_AGENT`) renders that variable directly into the Vault Agent template at deploy time without a manual sync step in `infra2`. For a release of contract version 3, see item 6.
2. Every Vault path in the rendered policy must be granted by the stack's committed `vault-policy.hcl` at `iac_ref`; a release that requests an ungranted Vault path fails closed before deploy.
3. Non-Vault fields that the image requires at start (`release`, `decision`, or `required`/`injected` `code` fields) must be supplied by the stack `compose.yaml` and `env.manifest.json` at `iac_ref`. Plain `code` defaults (`required=False`, `injected=False`), descriptions, `has_default`, `sensitive`, and `ci` are ignored.
4. When a release needs a new non-Vault compose variable or a new Vault policy path, add it to the stack `compose.yaml` in `infra2`. For an App stack, run `uv run python tools/app_manifest_sync.py --write` (it regenerates `env.manifest.json` and the `secrets_render` files); for another stack, edit `env.manifest.json` and run `uv run python -m common.security.secrets_render --write`. Cut an `infra2` release, and promote it to production when needed.
5. The `env.manifest.json` of `finance_report/app`, `truealpha/app` and `truealpha/data_engine` is generated (#1822, #1823). It is the merge of the App manifests at the `release_tag` in `harness/repos.yaml`: `APP_UPSTREAM_MANIFESTS`, plus `COMPOSE_ONLY_MANIFESTS` in `common/deploy/app_manifest_sync.py` (the finance_report frontend manifest). Do not edit these copies. `uv run python tools/app_manifest_sync.py --check` compares each copy with the projection. `--write` rewrites each copy and its `secrets_render` files. When the train PR advances an App tag, `sync_app_releases` runs the writer, and the PR carries the regenerated files. `infra-ci` runs `--check` (shard 1). `test_the_stack_supplies_every_contract_field_of_the_generated_copy` checks, independently of the release, that the compose file or the Vault template sets each contract field of each copy. A projection drops a field that a newer release dropped, so a rollback to an older App release on a newer `infra2` can fail closed with a gap.
6. Each of these three stacks also holds `env.binding.json` (#2167). It states how infra2 supplies each variable: `source`, `provided_by`, `composed_from`, `store_key`, `scope`, `ci`, `injected` and `aliases`. It is the second output of the projection: `--write` rewrites it and `--check` compares it, as for the copy. An App manifest of contract version 2 (SDK 4.14 line) states these facts itself, so the entries of its variables follow the App. An App manifest of contract version 3 (SDK 4.15 line) states the application facts only. The projection then joins the manifest with the binding file of the working tree, so the entries of its variables stay as infra2 wrote them. `verify_app_manifests` joins a version 3 release with the binding of the infra2 release (`iac_ref`). For such a release, the `source` and `injected` of items 1 and 3 come from that binding. A version 3 variable with no entry gets the default of the application. The join fails, in `--check`, in `--write` and in the deploy preflight, in two cases: a variable that is required or has no default has no entry, or a variable of the joined manifest breaks a supply rule of the model (`supply_errors`; for example, a secret whose only source is a code default). The join reads one manifest. The rule that each `composed_from` name is a declared variable runs on the merged copy (`secrets_render`), as for version 2. An empty entry (`{}`) states that the compose file of the stack supplies the value of a required variable. To change the supply of a variable that only version 3 manifests declare, edit its entry and run `--write`. For a variable that a version 2 manifest and a version 3 manifest declare, the first manifest in the merge order decides. `--write` removes an entry that no manifest at the pinned release declares: add the entry of a new variable in the change that advances the App tag. A lost entry of an optional variable that is not a secret fails no check; the diff of the copy in the pull request shows it. The model and the join are in `common/security/manifest_model.py`.

---

## 2. 1Password Vault 结构

Bootstrap 依赖 1Password CLI (`op`)，使用 **`Infra2`** vault 存储所有凭证。

### 2.1 Items 结构

| Item | 用途 | 分类 | 写入时机 |
|------|------|------|----------|
| `init/env_vars` | 种子变量（VPS_HOST, INTERNAL_DOMAIN） | 配置 | 初始化时手动创建 |
| `infra2.0 Credentials File` | Connect 凭证文件 | 机器读 | 从 1Password.com 下载 |
| `infra2.0 Access Token: infra2.0` | Connect API Token | 机器读 | 创建时自动生成 |
| `Service Account Auth Token: Infra2` | 1Password CLI Service Account Token | 机器读 | 供 `op` CLI 在 CI/IaC Runner 中免交互读取 Infra2 |
| `bootstrap/cloudflare` | Cloudflare DNS Token/Zone | 机器读 | 初始化时手动创建 |
| `bootstrap/vault/Root Token` | Vault root token | 机器读 | Vault 初始化时写入 |
| `bootstrap/vault/Unseal Keys` | Vault unseal keys (5 keys) | 机器读 | Vault 初始化时写入 |
| `bootstrap/dokploy/admin` | Dokploy Web UI 密码 | **Web UI** | 手动创建 |
| `platform/s3/admin` (`platform/minio/admin` alias, `-staging` 可选) | S3 root 凭证（S3 API） | S3 API | 部署时写入 |
| `platform/authentik/admin` | Authentik Web UI 密码 | **Web UI** | 从 Vault 复制 |

> **注意**: `bootstrap/vault/Unseal Keys` 是 unsealer 自动解封 Vault 的关键，必须包含 `Unseal Key 1-5` 字段。
> S3 API（`s3.zitian.party` / `s3-staging.zitian.party`）以及 S3 Console 域名（`s3-console.zitian.party` / `s3-console-staging.zitian.party`）通过 Traefik 暴露。

Token boundaries:

- `OP_SERVICE_ACCOUNT_TOKEN` is only for the 1Password CLI (`op`). It is consumed
  by local automation, CI, and IaC Runner subprocesses when they need to read
  Infra2 items.
- `OP_CONNECT_TOKEN` is only for 1Password Connect API clients. It is consumed by
  `vault-unsealer` and by the 1Password Connect deploy verifier. It must come
  from `infra2.0 Access Token: infra2.0` and match the
  deployed `1password-credentials.json`.
- `infra2.0 Credentials File` is mounted into the
  `op-connect-api` and `op-connect-sync` containers. The Connect containers do
  not consume `OP_SERVICE_ACCOUNT_TOKEN`.
- `bootstrap/vault/Root Token` is a Vault token. A successful Vault Web UI login
  and a successful Vault HTTP API token lookup are separate checks; automation
  that writes Vault KV requires a token with the needed API policy.

`bootstrap/cloudflare` 推荐字段：

- `CF_API_TOKEN`
- `CF_WORKER_API_TOKEN`: Workers deploy token for `deploy-cloudflare-watchdog.yml` (1Password `bootstrap/cloudflare-worker` → `CLOUDFLARE_WORKER_API_TOKEN`); the DNS token `CF_API_TOKEN` has no Workers permission.
- `CF_ZONE_ID`（可选，缺省时用 `CF_ZONE_NAME` 或 `INTERNAL_DOMAIN` 查找）
- `CF_ZONE_NAME`（可选）
- `CF_RECORDS`（可选，逗号分隔默认子域名列表）

### 2.2 创建 Infra2 Vault

```bash
# 首次设置时创建
op vault create "Infra2" --description "Infrastructure secrets"

# 创建种子变量 item
op item create --category=login --title="init/env_vars" --vault="Infra2" \
  "VPS_HOST[text]=<your_vps_ip>" \
  "VPS_SSH_USER[text]=root" \
  "INTERNAL_DOMAIN[text]=<your_domain>"
```

---

## 3. Bootstrap Phase

Bootstrap 不追求自动化，追求**可复现**。每个组件的 README 包含手动操作步骤。

### 3.1 Phase 检测

```bash
invoke local.phase   # 检测当前 bootstrap 阶段
invoke local.bootstrap  # 校验 1Password 的 init/env_vars（不生成本地 .env）
```

### 3.2 Phase 顺序

| Phase | 前置条件 | 操作 | 产出 |
|-------|---------|------|------|
| 0 | 1Password CLI 已登录 | `local.bootstrap` | 校验 init/env_vars（无本地文件） |
| 1 | VPS 可访问 | 安装 Dokploy | Dokploy Web UI |
| 2 | Dokploy 可用 | `1password.setup` | 1Password Connect |
| 3 | Connect 可用 | `vault.setup` | Vault 服务 |
| 4+ | Vault 可用 | platform 服务 | 生产服务 |

### 3.3 Vault 认证约定

运行时服务通过 **AppRole** 认证（`role_id` + `secret_id`）；旧的 `VAULT_APP_TOKEN` 周期 token
模型已全面退役（含 IaC Runner，#369；见 `docs/ssot/bootstrap.iac_runner.md` §6.4）。

| 变量名 | 权限 | 用途 | 存储位置 |
|--------|------|------|----------|
| `VAULT_TOKEN` | 由策略限定 | 部署任务读写 store：iac-runner 把自己的 **AppRole token** 以 `VAULT_TOKEN` 传给 `invoke *.sync` 子进程；本地 break-glass 用 `bootstrap/05.vault` 铸造的短期 token | 进程 env（不落盘、不进 GitHub Actions） |
| `VAULT_ROOT_TOKEN` | Root | **只在 `bootstrap/05.vault`**（`invoke vault.setup-approle` 生成策略与 AppRole）；其他代码接受它仅作过渡别名一个版本 | 1Password `op://Infra2/dexluuvzg5paff3cltmtnlnosm/Root Token`（item: `bootstrap/vault/Root Token`） |
| `VAULT_ROLE_ID` + `VAULT_SECRET_ID` | AppRole 登录凭证 (per-project, per-env, per-service) | 运行时 vault-agent 用 approle 登录读取密钥 | Dokploy 服务环境变量（`setup-approle` 注入） |
| `VAULT_ADDR` | — | vault-agent 连接地址（非敏感，但**必须存在**，否则 agent 卡住） | Dokploy 项目级 env |

### 3.4 App 接入 Vault（vault-init）

**核心原则**：应用容器不直接持久化密钥，运行时由 `vault-agent` 读取 Vault 并写入 `tmpfs`。

步骤：
1. **准备 Vault 密钥**：写入 `secret/data/<project>/<env>/<service>`（KV v2）。
2. **生成 AppRole**：`export VAULT_ROOT_TOKEN=<token> && DEPLOY_ENV=<env> invoke vault.setup-approle --project=<project> --service=<service> --deploy`。
3. **注入运行时凭证**：`setup-approle --deploy` 自动写 Dokploy env `VAULT_ROLE_ID`/`VAULT_SECRET_ID` 并触发 redeploy。
4. **Compose 接入**：增加 `vault-agent` sidecar（approle 模板见 `docs/onboarding/07.new-service-sop.md`），读取 Vault 并渲染到 `/vault/secrets/.env`。
5. **应用读取**：主容器 entrypoint 中读取渲染出的 `.env`。

约束：
- `VAULT_ADDR` 仅是地址，可放在项目级 env（非敏感）；**必须存在**，缺失会让 vault-agent 卡死（部署期 fail-closed）。
- `VAULT_ROLE_ID`/`VAULT_SECRET_ID` 必须绑定 `{project, env, service}`，不能跨环境复用。
- `/vault/secrets` 需要挂载 `tmpfs`，避免磁盘落地。

### 3.5 Web UI 密码同步到 1Password

Platform 服务的 Web UI 密码（如 Authentik）虽然机器生成存储在 Vault，但需要同步到 1Password 供人工登录：

```bash
# 从 Vault 读取密码并写入 1Password
vault kv get -field=bootstrap_password secret/platform/<env>/authentik | \
  op item create --category=login --title="platform/authentik/admin" \
    --vault=Infra2 "username[text]=akadmin" "password[password]=-"
```

这样浏览器插件可以自动填充 Web UI 登录表单。

---

## 4. 三层结构 (对应 Dokploy)

| Dokploy 层级 | 路径格式 | Vault 路径 (platform, KV v2) |
|--------------|----------|----------------------|
| **Project** | `{project}` | `secret/data/{project}/` |
| **Environment** | `{project}/{env}` | `secret/data/{project}/{env}/` |
| **Service** | `{project}/{env}/{service}` | `secret/data/{project}/{env}/{service}/` |

### 命名与映射规则

- `project` / `env` / `service` **不允许包含** `-` 或 `/`，避免路径歧义。
- 1Password item 标题可以用 `project-env-service`，与 `{project}/{env}/{service}` **直接替换** `/` ↔ `-`（`-` 仅作为分隔符）。
- `op://` 路径建议使用 item ID，避免编码歧义：
  - `op read 'op://Infra2/dexluuvzg5paff3cltmtnlnosm/Root Token'`（item: `bootstrap/vault/Root Token`）
  - 若字段名是 `Token`，改为 `.../Token`

### 本地文件（仅模板）

| 文件 | 内容 | Git 跟踪 |
|------|------|----------|
| `.env.example` | 仅 KEY（无 VALUE，随组件分布） | ✅ 进 Git |
| `.env` | 可选本地种子变量（手动维护） | ❌ 不进 Git |

---

## 5. 命令行工具

```bash
# 读取密钥（默认 Vault）
invoke env.get KEY --project=<project> --env=<env> --service=<service>

# 写入 1Password（human 值；下一次部署由 supply 复制进 Vault）
invoke env.set KEY=VALUE --project=<project> --env=<env> --service=<service> --type=root_vars

# 写入 Vault = break-glass：默认拒绝并给出指引；--break-glass 才写，并被每日 reconcile 报为 drift
invoke env.set KEY=VALUE --project=<project> --env=<env> --service=<service> --break-glass

# 预览（masked，默认 Vault）
invoke env.list-all --project=<project> --env=<env> --service=<service>

# 查看 init/env_vars
invoke env.init-status
```

### 5.1 使用 `--type` 指定凭证类型

```bash
# Bootstrap 凭证（1Password，路径无 env）
invoke env.get KEY --project=bootstrap --service=vault --type=bootstrap
invoke env.set KEY=VALUE --project=bootstrap --service=vault --type=bootstrap

# Root vars（1Password，路径含 env）
invoke env.get ADMIN_PASSWORD --project=platform --env=production --service=authentik --type=root_vars
invoke env.set ADMIN_PASSWORD=secret --project=platform --env=production --service=authentik --type=root_vars

# App vars（Vault，默认行为）
invoke env.get POSTGRES_PASSWORD --project=platform --env=production --service=postgres
# 等价于:
invoke env.get POSTGRES_PASSWORD --project=platform --env=production --service=postgres --type=app_vars
```

> 省略 `--service` 表示读取/写入环境级（`{project}/{env}`）密钥。
> 省略 `--type` 默认走 Vault（`app_vars`）——读是常规操作，**写需要 `--break-glass`**。

---

## 6. Python API

密钥与机密供给能力的**实现真源**位于 [`common/security/`](../../common/security/README.md)（`common/security/store.py`, `common/security/supply.py`, `common/security/prune.py`）。Vault token 取 `VAULT_TOKEN`（`VAULT_ROOT_TOKEN` 仅过渡别名）。

```python
from common.security.store import VaultSecrets, resolve_vault_token
from common.security.supply import apply_secret_supply
from common.security.registry import lookup

# 1. 运行时值 (Vault, 默认) —— 只读访问
token = resolve_vault_token()
client = VaultSecrets(path="platform/staging/postgres", token=token)
password = client.get("POSTGRES_PASSWORD")

# 2. 部署时机密供给 —— 走 Service manifest 声明式 supply，严禁手工敲入
service = lookup("platform", "alerting")
report = apply_secret_supply(service, "staging")  # 复制 / 生成 / 回写 / 核对
# report.ok, report.changed, report.missing (只有名字，绝不泄露值)
```

直接从 `common.security.store` 导入：
```python
from common.security.store import OpSecrets, get_secrets, generate_password
from common.security.supply import apply
```

`Deployer.apply_secret_supply` 在 `pre_compose` 里对每个注册过的服务调用它；新服务只需把
`env.manifest.json` 加进服务定义。

### 6.1 Type 参数说明

| Type | 返回类型 | 路径格式 |
|------|----------|----------|
| `None` (默认) | `VaultSecrets` | `secret/data/{project}/{env}/{service}` |
| `'app_vars'` | `VaultSecrets` | `secret/data/{project}/{env}/{service}` |
| `'bootstrap'` | `OpSecrets` | `{project}/{service}` (无 env) |
| `'root_vars'` | `OpSecrets` | `{project}/{env}/{service}` |

---

## 7. 设计约束

### ✅ 推荐模式
- 使用 `invoke env.*` 命令读写远端
- 使用 `get_secrets()`/`OpSecrets` 在代码中**读**配置；写入由 `common/security/supply.py` 按 manifest 完成
- **默认不指定 `--type`**，走 Vault（读）
- 需要 1Password 时**显式声明** `--type=bootstrap` 或 `--type=root_vars`
- `.env.example` 仅作为 KEY 清单（用于 `Deployer` 校验）
- 每个组件 README 包含完整手动步骤

### ⛔ 禁止模式
- **禁止** 手工写 Vault（`env.set` 默认拒绝；`--break-glass` 会被每日 reconcile 报出）
- **禁止** 在 `deploy.py` 里自写 1Password ↔ Vault 同步——在 manifest 里声明 source
- **禁止** 本地存储实际环境变量值
- **禁止** 在代码中硬编码密钥
- **禁止** 提交任何 `.env` 文件到 Git

---

## Used by

- [docs/ssot/README.md](./README.md)
- [bootstrap/README.md](https://github.com/wangzitian0/infra2/blob/main/bootstrap/README.md)
