# 域名与路由架构 SSOT

> **SSOT Key**: `platform.domain`
> **核心定义**: 定义公网域名、容器域名、Traefik 路由的分层架构，以及 Dokploy 域名配置规范。

## 1. 真理来源 (The Source)

| Fact | Upstream |
|---|---|
| Cloudflare DNS, edge certificate and origin certificate | [`bootstrap.dns_and_cert.md`](./bootstrap.dns_and_cert.md), `bootstrap/02.dns_and_cert/tasks.py` |
| Public host of a service | the Traefik labels or `x-routes` in its `compose.yaml`, or `subdomain` in its `deploy.py` |
| `ENV_DOMAIN_SUFFIX`, `ENV_SUFFIX` | `common/core/environ.py` (`get_env`) |
| Container name of a service | `container_name` in its `compose.yaml` |
| ForwardAuth (SSO) of a service | the `forwardauth` labels, or an `x-routes` route with `sso`, in its `compose.yaml`. Procedure: [`platform.sso.md`](./platform.sso.md) |

## 4. 路由配置方式对比

One owner routes each public service:

- A service with SSO (ForwardAuth) or other code-owned middleware: Traefik labels in its `compose.yaml`, and `subdomain = None` in its `deploy.py`.
- A simple public HTTP service, for example the IaC Runner: a Dokploy domain (`subdomain` in its `deploy.py`) and no Traefik router labels.
- Both on one service: not permitted. `common/tests/test_domain_routing_policy.py` refuses a deployer that sets `subdomain` while its compose file has `traefik.http.routers.*` or `traefik.http.services.*` labels.
- A host outside the wildcard record `*.${INTERNAL_DOMAIN}` needs its own DNS record: `invoke --help dns-and-cert.add`.

## 6. 设计约束 (Dos & Don'ts)

### ✅ 推荐模式 (Whitelist)

- **容器间通信用容器名**: `platform-authentik-server${ENV_SUFFIX}:9000`
- **公网访问用公网域名**

### ⛔ 禁止模式 (Blacklist)

- **反模式 B**: 在 SSO 回调 URL 使用容器名（浏览器无法访问）
- **反模式 C**: 硬编码域名在代码中（应使用环境变量 `INTERNAL_DOMAIN`）
- **反模式 D**: 手动在 Cloudflare UI 添加记录后不同步到 tasks.py

## 7. 验证与测试 (The Proof)

- `common/tests/test_domain_routing_policy.py`
- `pytest e2e_regressions/tests/apps/test_portal_sso.py -m smoke`: the job `e2e-regressions-smoke` of `.github/workflows/ops-checks.yml` runs the smoke tier on the schedule of that workflow.

## 8. 故障排查

| 问题 | 可能原因 | 解决方案 |
|------|---------|---------|
| "502 Bad Gateway" | 容器未启动或端口错误 | 检查 `docker ps` 和 compose.yaml 端口配置 |
| "404 Not Found" | Traefik 路由未生效 | 检查 labels 语法和 Traefik logs |
| "SSL 证书无效" | Let's Encrypt 申请失败 | 检查 DNS 解析和 80 端口可达性 |
| "DNS 无法解析" | Cloudflare 记录缺失 | 运行 `invoke dns-and-cert.apply` |
| "重定向循环" | ForwardAuth 地址错误 | 检查 middleware 地址是否为容器名 |
