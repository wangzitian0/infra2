# E2E 回归测试 SSOT

> **SSOT Key**: `ops.e2e`
> **Scope**: tests that run against a live environment. Unit test coverage: [ops.test_coverage.md](./ops.test_coverage.md).

## 1. 真理来源 (The Source)

| Fact | Upstream |
|------|----------|
| Test suites, usage, scoring and contract rules | [`e2e_regressions/README.md`](../../e2e_regressions/README.md) |
| Target environment and fixtures | `e2e_regressions/conftest.py` |

## 2. 架构模型

Job `e2e-regressions-smoke` of `.github/workflows/ops-checks.yml` runs the `smoke` marker against production. `common/tests/test_e2e_regressions_ci_wiring.py` checks the job.

### 测试分级 (Test Pyramid)

Markers and their meaning: `markers` in `e2e_regressions/pytest.ini`. CI runs only `smoke`. No CI job runs the other markers.

## 3. 设计约束 (Dos & Don'ts)

### ✅ 推荐模式 (Whitelist)

- **模式 A**: Make each test idempotent. A second run must give the same result.

### ⛔ 禁止模式 (Blacklist)

- **反模式 A**: **禁止** 在测试代码中硬编码敏感信息（必须通过 Env 注入）。
- **反模式 B**: **禁止** 依赖外部不稳定服务（如公网 API）导致 Flaky Test。

## 4. 标准操作程序 (Playbooks)

### SOP-001: 添加新测试

Add a test only where Standing decisions D7 (Workspace tier) keeps one. Put it under `e2e_regressions/tests/`. List it in the `proofs` of its key in [`MANIFEST.yaml`](MANIFEST.yaml).

## 5. 验证与测试 (The Proof)

Proof files: key `ops.e2e` in [`MANIFEST.yaml`](MANIFEST.yaml).
