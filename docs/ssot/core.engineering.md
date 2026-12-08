# Infra2 工程与文档准则

> **Scope**: the code style, document rules and operating rules of infra2. Navigation: [`docs/README.md`](../README.md).

## 代码风格

- **DRY**：避免重复代码，使用函数/类/模块/组件等抽象。
- **避免魔法数字**：使用常量/枚举/配置文件等替代。
- **尽可能复用已有的库**：动手前永远先检查 common 目录 [README.md](../../common/README.md)。
- **不造新轮子**：新增告警路径必须注册 signal（`common/core/no_new_wheels_lint.py` 阻断 CI）；新增常驻监视 = probe-runner 的 `ResidentWatcher` 插件（`common/observability/watchers/resident.py`），不新建 sidecar/compose 服务；新增定时 ops 检查挂 `ops-checks.yml` 并声明 `# signal:`；服务级运维事实（探针/信号/备份/密钥）只声明在该服务 `deploy.py` 的 Facet 上，由注册表派生，不另开清单。入口全景见 [tools/README.md](../../tools/README.md)。
- Compute a set from what it depends on. Write a hand list only when you cannot compute the set, and give that list a guard that can fail.
- Monitoring targets come from the service registry (`common/core/registry.py` and the `prod_only` flag of each `deploy.py`). Signal source: [`watchdog-signals.yaml`](watchdog-signals.yaml). Consistency audit: `tools/watchdog_consistency_audit.py`.
- Local and remote tests: the Root tier rule "Local and remote test segregation". Local budget: cell `local.pre` of the SDK `stages.yaml`.

## 文档准则

- Each fact has one upstream (`AGENTS.md`, "Core mandatory principles"). A doc keeps only the facts that no code, tool, skill, live system or issue holds.
- `docs/ssot/` holds facts held nowhere else. A layer `README.md` tells what its directory is for. `docs/onboarding/` is the reading path of an App author. `docs/runbooks/` holds on-call steps.
- Current work is in GitHub issues. Closed projects are in [`docs/project/archive/README.md`](../project/archive/README.md).
- `tools/gen_ssot_index.py` generates `docs/ssot/README.md` from `docs/ssot/MANIFEST.yaml`. Change MANIFEST, not the README.
- A doc that a generator reads is configuration: `detect-changes` in `.github/workflows/infra-ci.yml` does not class it as doc-only (proof: `common/tests/test_generated_doc_indexes_are_guarded.py`).
- Templates: [`docs/README_template.md`](../README_template.md) and [`template.md`](template.md).
- Task flow: the `dev_env` flow skills (`init`, `audit`, `ssot`, `auto`, `smoke`, `close`).

## 运营准则

- **工具优先级**：mcp > cli > api > ssh > web 浏览器。
- **drift 修复**：可以手动创建测试或修补线上问题，但必须确保代码修复，合并后 apply 一次消除 drift。
- Downtime risk: `AGENTS.md`, section "Security and hard boundaries".
- **退出码只从没接管道的调用里读**：`cmd | tail` 之后的 `$?` 是 `tail` 的状态，不是 `cmd` 的。
  要看输出又要看退出码时，先 `out=$(cmd 2>&1); rc=$?`，再打印 `$out`。
