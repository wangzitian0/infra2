# Platform Automation SSOT

> **SSOT Key**: `platform.automation`  
> **核心定义**: Platform 模块的自动化采用 Deployer 模式 + Invoke tasks（**怎么跑一次部署**的 SOP）。
> **触发 / 发布 / 什么是 live** 不归这里——由 [ops.pipeline.md](./ops.pipeline.md) 拥有;本文只讲服务 deployer 机制与 SOP。

## 1. 真理来源 (The Source)

| Fact | Upstream |
|---|---|
| Service directory layout | [`platform/README.md`](../../platform/README.md) |
| Deployer base class and its steps | `common/deploy/deployer.py` (`Deployer`, `make_tasks`) |
| `status()` helper | `common/common.py` (`check_service`) |
| Task loader and task names, with the prefixes of App layers | `tools/loader.py` |
| Environment selection: `DEPLOY_ENV`, `INFRA_ENVIRONMENT` | `common/core/environ.py` (`get_env`) |
| Packages of `common/` | [`common/README.md`](../../common/README.md) |

## 3. 设计约束 (Dos & Don'ts)

### ⛔ 禁止模式

- **反模式 A**: 禁止在 deploy.py 模块级导入 shared_tasks
- **反模式 B**: 禁止硬编码环境变量，使用 get_env()

## 4. 标准操作程序 (Playbooks)

- **SOP-000 本地 CLI 就绪检查**: `common/core/local_init.py` (`invoke --list local`).
- **SOP-001 部署服务**: `python -m tools.deploy_v2 --help`. The CLI tasks of a service are `<service>.status` and `<service>.sync` (`make_tasks` in `common/deploy/deployer.py`). A deploy to production is a production change: Root section `Production reservation`.
- **SOP-002 检查服务状态**: `DEPLOY_ENV=<env> invoke <service>.status`. A service with shared tasks also has `<service>.shared.status` (`invoke --list`).
- **SOP-003 管理密钥**: `tools/env_tool.py` (`invoke --help env.get`, `invoke --help env.set`).
- **SOP-004 创建 Dokploy 环境**: `tools/dokploy_env.py` (`invoke --help dokploy.env-ensure`).
- **SOP-005 部署非 platform 项目**: `python -m tools.deploy_v2 --help`. AppRole: [`db.vault-integration.md`](./db.vault-integration.md#sop-002).

## 5. 验证与测试 (The Proof)

`common/tests/test_deployer.py`, `common/tests/test_dokploy.py`.
