# 认证与授权 SSOT

> **SSOT Key**: `platform.sso`
> **核心定义**: 定义基于 Authentik (IdP) 的统一身份认证体系，以及应用接入规范。

## 1. 真理来源 (The Source)

- Authentik services and the inline token-init script: [`platform/10.authentik/compose.yaml`](../../platform/10.authentik/compose.yaml). SSO tasks (root token in the Vault key `root_token`, admin group, proxy application, group policies): [`platform/10.authentik/shared_tasks.py`](../../platform/10.authentik/shared_tasks.py).

## 3. 访问控制模型

| 方式 | 适用场景 | 说明 |
|------|---------|------|
| **Forward Auth** | 静态服务、无法改代码 | Traefik 中间件检查，通过标签配置 |
| **OIDC** | 原生支持 OIDC 的应用 | 标准 OAuth2 流程 |

- Groups: `authentik.shared.create-proxy-app --allowed-groups` binds one group-membership expression policy for each group to the application. It creates a group that does not exist.
- Authentik 没有固定的 admin 组名。组的 `is_superuser` 属性控制 Authentik 后台权限，与应用访问控制无关。

## 4. 标准操作程序 (Playbooks)

- **SOP-001 初始化 SSO 系统**: run `authentik.shared.create-root-token`, then `authentik.shared.setup-admin-group` (`invoke --help authentik.shared.create-root-token` gives the credentials and `--force`). The tasks `portal.sso-setup` and the `sso-setup` task of each Canary App (for example `todo-v4-16-app.sso-setup`) run both tasks, then register their application.
- **SOP-002 新增 Forward Auth 应用（推荐）**:
    1. **deploy.py**: 设置 `subdomain = None`（禁用 Dokploy 域名配置）
    2. **compose.yaml**: Traefik labels for the router and the `forwardauth` middleware. Write the labels by hand (`platform/21.portal/compose.yaml`), or write an `x-routes` route with `sso` (`todo_v4_16/todo_v4_16/10.app/compose.yaml`) that `common/deploy/compose_rules.py` (`compile_compose`) turns into labels.
    3. **Cloudflare**: 确保泛域名 `*.${INTERNAL_DOMAIN}` 已解析到 VPS
    4. **Authentik**: 运行 `invoke authentik.shared.create-proxy-app`（`invoke --help authentik.shared.create-proxy-app`）
    5. **验证**: 确认 Dokploy UI 中该服务的 Domain 字段为空
- **SOP-003 新增 OIDC 应用** (the application supports OIDC):
    1. Log in to the Authentik UI. Its host: `common.core.environ.SERVICE_SUBDOMAINS`, key `sso`.
    2. 创建 **Provider (OAuth2/OIDC)**，记录 Client ID/Secret
    3. 创建 **Application** 并绑定 Provider
    4. Declare the client ID and the client secret as `human` keys ([`bootstrap.vars_and_secrets.md`](./bootstrap.vars_and_secrets.md) §1.4). Write each value with `invoke env.set` (`tools/env_tool.py`). The deploy copies the values into Vault.
    5. 在应用侧配置 OIDC 回调
- **SOP-004 轮换 Client Secret**: make a new secret in the Authentik UI. Write it with `invoke env.set`, then deploy the App. The deploy copies a changed value into Vault (`common.security.supply.apply_secret_supply`). Then restart the App so that it loads the new value.

## 6. 设计约束 (Dos & Don'ts)

- **CLI 自动化**：使用 `invoke authentik.shared.*` 任务
- **反模式 A**: 禁止多层认证叠加（Portal Gate + App OIDC）
- **反模式 B**: 禁止共享 Client Secret（每应用独立）
- **反模式 C**: 禁止在代码中硬编码 Token

## 7. 验证与测试 (The Proof)

- Tests: `e2e_regressions/tests/apps/test_portal_sso.py`, `common/tests/test_authentik_sso_setup_env.py`, `common/tests/test_authentik_token_init.py`.
- Live: `DEPLOY_ENV=<env> invoke authentik.shared.status` and `invoke authentik.shared.list-apps`. A user who is not in an allowed group gets `403 Forbidden` after login.

## 8. 故障排查

- 401 Unauthorized on the Authentik API: 在 Authentik 删除 `root-automation` token，再运行 `invoke authentik.shared.create-root-token --force`（token-init 脚本重用已存在的 token）
- 重定向循环: 检查 external_host 与实际域名
