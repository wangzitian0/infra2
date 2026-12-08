# 单测覆盖率不退化 SSOT

> **SSOT Key**: `ops.test_coverage`
> **Scope**: the no-regression gate of the `common` and `tools` line coverage. Live-environment tests: [ops.e2e-regressions.md](./ops.e2e-regressions.md).

## 1. 真理来源 (The Source)

| Fact | Upstream |
|------|----------|
| Coverage floor | [`coverage-baseline.json`](./coverage-baseline.json) |
| Gate rule | `common.core.ci_contract.check_no_regression`. Options and tolerance: `tools/coverage_regression_audit.py --help` |
| Coverage run | Jobs `test-unit-shard` and `test-deployer-logic` of `.github/workflows/infra-ci.yml` |
| PR gate | Step `Gate coverage regression` of `.github/workflows/infra-ci.yml` |
| Shard rule and weights | The docstring of `common/ci_plugins/pytest_shard.py` |

## 2. 设计约束 (Dos & Don'ts)

- The gate stops only a drop below the baseline. It sets no fixed minimum.
- Do not add `e2e_regressions/` to the measured packages. Its tests run against a live environment.

## 3. 标准操作程序 (Playbooks)

### SOP-001: 提交一次覆盖率提升

覆盖率只在 CI 生成。从 PR head 的 `infra-ci.yml` run 下载 artifact `infra2-coverage-context`（`coverage/infra2-coverage.xml`），不在本地跑全量覆盖率。

```bash
gh run download <run-id> --name infra2-coverage-context --dir coverage
uv run python tools/coverage_regression_audit.py --update-baseline
git add docs/ssot/coverage-baseline.json
```

## 4. 验证与测试 (The Proof)

Proof files: key `ops.test_coverage` in [`MANIFEST.yaml`](MANIFEST.yaml).
