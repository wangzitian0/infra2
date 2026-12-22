# infra2 workspace harness

`infra2` 基础设施实现与部署控制面，以及协同 `infra2-sdk` 和自主 App 的发布火车
harness。Harness 只拥有 infra2 与 SDK 的协作边界；workspace 通用规则与偏好在
`dev_env`（[AGENTS.md](AGENTS.md)）；App 保持独立仓库和发布节奏。

## Workspace Harness

```bash
uv run python -m tools.harness check
uv run python -m tools.harness status --fetch
```

Options: `uv run python -m tools.harness --help`. 各仓库的架构、工作与验证入口见 [harness/README.md](harness/README.md#repository-entry-points)，架构真源见
[Harness Control Plane SSOT](docs/ssot/core.harness.md)。

## 🚀 Quick Start

```bash
# 前置：安装 1Password CLI 与 uv
# macOS: brew install 1password-cli
# uv 必须等于 pyproject.toml 的 [tool.uv] required-version（与 runner 镜像一致），装最新版会被 uv 自己拒绝。
# 在仓库根目录执行，版本号从 pyproject.toml 读取，不手写：
pip install "uv$(python3 -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['tool']['uv']['required-version'])")"
# pip 报 externally-managed-environment（Debian、Homebrew 的 Python）时：先建 venv，在 venv 里执行，再把它的 bin 放到 PATH 最前。

# 1. 初始化本地依赖
invoke local.init

# 2. 登录 1Password CLI（首次）
op signin

# 3. 验证 init/env_vars (VPS_HOST, INTERNAL_DOMAIN)
invoke local.bootstrap

# 4. 验证环境
invoke check-env

# 5. 查看可用命令
invoke --list
```

本文示例默认使用 `invoke`；若未激活虚拟环境，请使用 `uv run invoke` 代替。
`invoke local.init` 会对比已装 uv 与 `required-version`，不一致时打印安装命令；uv 版本不对时 `uv run invoke` 本身会先被 uv 拒绝，此时请在已激活的虚拟环境里运行 `invoke local.init`。
Commands: `invoke --list`. Deploy: `python -m tools.deploy_v2 --help`. Secrets: `invoke --help env.get` and `invoke --help env.set`.

## Repository boundary

跨仓库稳定契约由固定版本
[`infra2-sdk`](https://github.com/wangzitian0/infra2-sdk/releases) 提供。一次生产部署由一个已在 Staging 验证的 infra2 release tag 确定：它固定各 App 的发布版本
（`harness/repos.yaml`）；SDK 版本由各仓库自己的锁文件固定。App 的本地规范、CI 与发布流程保持自治。
详见 [Workspace Harness](harness/README.md) 和
[Core repository boundary](docs/ssot/core.md#31-repository-dependency-boundary)。

## 📚 文档入口

- Navigation index: [docs/README.md](docs/README.md). Agent rules: [AGENTS.md](AGENTS.md).
- Environments and secrets: [docs/ssot/core.environments.md](docs/ssot/core.environments.md) and [docs/ssot/bootstrap.vars_and_secrets.md](docs/ssot/bootstrap.vars_and_secrets.md).
- Delivery model: [docs/ssot/ops.pipeline.md](docs/ssot/ops.pipeline.md). Service onboarding and retirement: [docs/ssot/ops.service-lifecycle.md](docs/ssot/ops.service-lifecycle.md).
- Apps: [finance_report/README.md](finance_report/README.md) and [truealpha/README.md](truealpha/README.md).

## 🔗 相关链接

- 📖 Documentation: https://wangzitian0.github.io/infra2/
- 🔑 Secrets: 1Password (`Infra2` vault)
- 🌐 Dokploy: `https://cloud.{INTERNAL_DOMAIN}`
