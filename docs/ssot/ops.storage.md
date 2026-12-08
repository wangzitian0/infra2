# 存储与备份 SSOT

> **SSOT Key**: `ops.storage`
> **Scope**: where each stateful service keeps its data on the host, and the host disk and quarantine procedures.

## 1. 真理来源 (The Source)

| Fact | Upstream |
|------|----------|
| Data directory of a platform service | `DATA_PATH` in its `compose.yaml`. Its value: `data_path_for_env` in `common/deploy/deployer.py` |
| Vault data directory | `bootstrap/05.vault/compose.yaml` |
| Backup list | The `BackupFacet` of each `deploy.py`, loaded by `common.backup.verification.load_backup_inventory` |
| Backup, restore and rehearsal procedures | [`ops.recovery.md`](./ops.recovery.md) SOP-004 to SOP-006A |
| Backup tiers and retention | `tools/host_backup.sh`: the header and the section `Remote Retention` |
| Host disk limit | `expected` of the `host-disk` `ProbeFacet` in `platform/12.alerting/deploy.py` |

## 2. 架构模型

| 存储类型 | 位置 | 适用场景 |
|----------|------|----------|
| **Bootstrap** | `/data/bootstrap/<service>` | 1Password / Vault |
| **Platform** | `/data/platform/<service>${ENV_SUFFIX}` | Postgres / Redis / Authentik |

## 3. 设计约束 (Dos & Don'ts)

### ✅ 推荐模式 (Whitelist)

- **模式 A**: 所有有状态服务必须显式挂载到 `/data/...`。

### ⛔ 禁止模式 (Blacklist)

- **反模式 A**: **禁止** 将数据库数据落在容器临时目录。
- **反模式 B**: **严禁** 未备份直接删除 `/data`。

## 4. 标准操作程序 (Playbooks)

<a id="sop-001"></a>

### SOP-001: 扩容磁盘

- **触发条件**: The `host-disk` probe fails. Its limit: §1.
- **步骤**:
    1. 扩容 VPS 磁盘（云厂商操作）。
    2. 在宿主机扩展文件系统。
    3. 运行服务自检：`invoke postgres.shared.status` / `invoke redis.shared.status`。

### SOP-002: 迁移数据目录

- **触发条件**: 迁移到新磁盘或新路径
- **步骤**:
    1. 停止对应服务（Dokploy Stop）。
    2. 迁移 `/data/<layer>/<service>${ENV_SUFFIX}` 目录（非生产带后缀）。
    3. 启动服务并验证健康。

### SOP-003: 宿主机残留回收站隔离与延迟清理 (Host Quarantine & 15-Day Delayed Purge)

- **触发条件**: 清理 VPS 宿主机历史残留目录、旧归档或退役脚本
- **策略**: 采用两阶段“先隔离、后清除”机制，严禁在生产宿主机直接执行无缓冲的 `rm -rf`。
- **物理位置**: `INFRA2_QUARANTINE_DIR` in `bootstrap/01.dokploy_install/host_guard/host_quarantine.sh`. The script also holds the targets, the manifest fields and `INFRA2_QUARANTINE_TTL_DAYS`.
- **步骤**:
    1. 只读扫描：`bootstrap/01.dokploy_install/host_guard/host_quarantine.sh --check`（零副作用列出残留项、权限漂移与退役 cron）。
    2. 迁入回收站：`host_quarantine.sh --stage`。
    3. 观察期核查：`host_quarantine.sh --list`（期间若需回滚可直接按 `original_path` 迁回）。
    4. 到期物理清理：执行 `host_quarantine.sh --purge-expired`。清理规则只有一份定义：`bootstrap/01.dokploy_install/host_guard/quarantine_purge.py`。
    5. 自动执行：宿主机卫生计划（`tools/host_hygiene_schedule.py`，由 `ops-checks.yml` 的 `host-hygiene-schedule` 写入）内嵌同一份 `quarantine_purge.py`。手动重放仍用步骤 4 的命令。

## 5. 验证与测试 (The Proof)

Proof files: key `ops.storage` in [`MANIFEST.yaml`](MANIFEST.yaml), plus `common/tests/test_quarantine_purge.py` and `common/tests/test_host_hygiene_schedule.py`.
