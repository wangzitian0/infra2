# 故障恢复 SSOT

> **SSOT Key**: `ops.recovery`
> **Scope**: recovery paths, break-glass access, and the backup, restore and rehearsal procedures.

## 1. 真理来源 (The Source)

> **原则**：1Password 是最终的信任根 (Root of Trust)。只要它还在，基础设施就可重建。

- Master keys and their 1Password items: [bootstrap.vars_and_secrets.md](./bootstrap.vars_and_secrets.md).
- Backup list: the `BackupFacet` of each `deploy.py`, loaded by `common.backup.verification.load_backup_inventory`.

## 2. 架构模型 (恢复路径)

| 故障 | 恢复 | 依赖 |
|------|------|------|
| Dokploy 挂了 | [`bootstrap/01.dokploy_install/README.md`](../../bootstrap/01.dokploy_install/README.md) | 1Password: SSH Key |
| Vault Sealed | SOP-001 | 1Password: Unseal Keys |
| SSO 不可用 | SOP-003 | 1Password: Root Token |
| DB 丢数据 | SOP-002 | Off-host backup (SOP-004 to SOP-006A) |
| VPS 全灭 | SOP-006B | 1Password and the off-host backup |
| vault-agent 缺凭证 | SOP-007 | Vault AppRole |

## 3. 设计约束 (Dos & Don'ts)

### ✅ 推荐模式 (Whitelist)

- **模式 A**: 必须定期验证 1Password 中的密钥是否有效（演练）。
- **模式 B**: 必须将 `/data` 的关键数据备份到异地。
- **模式 C**: Register each deployer-owned `DATA_PATH` in the backup inventory. `common/tests/test_backup_verification.py` checks it.

### ⛔ 禁止模式 (Blacklist)

- **反模式 A**: **禁止** 仅依赖 Vault 存储自身的 Unseal Keys（死锁）。

## 4. 标准操作程序 (Playbooks)

### SOP-001: Vault 解封 (Unseal)

`bootstrap/05.vault/unsealer.py` unseals Vault automatically. Manual fallback: the unseal steps in [`bootstrap/05.vault/README.md`](../../bootstrap/05.vault/README.md).

### SOP-002: 平台数据库恢复

- **触发条件**: Platform PG 数据损坏
- **先取证**：Find the environment and the service ID. Select one archive and its SHA256 from the latest manifest of that environment (`common.backup.verification.latest_manifest_path`).
  用 SOP-004 验证完整 manifest，再从异地拉取所选归档并核对实际字节与 SHA256。
  环境专用 manifest 缺失或服务条目不全即暂停，不能猜测旧 `manifest.json` 的环境。
- **先隔离恢复**：在替换任何在线数据前，使用 SOP-006A 的沙箱恢复证明该归档可读。
  记录归档时间、演练结果和当前故障库的只读快照；禁止把未验证的文件直接灌入在线库。
- **生产切换**：停写、选择新数据库实例或隔离目标、执行服务专属恢复、校验业务不变量、
  再切换依赖方。In production, this is a production change (Root section `Production reservation`).
  必须先在同版本隔离目标完成演练并记录实际命令和结果，不能把演练 PASS 当成在线切换 PASS。

### SOP-003: 紧急访问 (Break-glass)

- **触发条件**: SSO 不可用，需操作 Vault
- **步骤**:
    1. 从 1Password `Infra2` vault 的 **`bootstrap/vault/Root Token`** 条目读取
       `Root Token` 字段；`bootstrap/vault/Unseal Keys` 只用于 SOP-001 解封。
    2. 在可信的操作终端先确认 `INTERNAL_DOMAIN` 指向目标环境，执行
       `export VAULT_ADDR="https://vault.${INTERNAL_DOMAIN:?set INTERNAL_DOMAIN}"`。
       用 `read -r -s -p 'Vault root token: ' VAULT_TOKEN; printf '\n'; export VAULT_TOKEN`
       从交互式提示输入 token，随后用 `vault token lookup` 确认权限，再完成紧急操作。
       结束后立即 `unset VAULT_TOKEN`。不要运行会把 root token 缓存到本机 token
       helper 的普通 `vault login`，也不要把 token 写入命令参数、工单或日志。

### SOP-004: 备份 freshness 验证

Run `uv run python tools/backup_verification.py --manifest <manifest> --json`. The manifest shape and the failure rules: `common.backup.verification.verify_backup_manifest`.

### SOP-006: On-host scheduled backup runner (logical dumps + tiered retention)

- Behavior, failure rules, environment and manual runs: the header of `tools/host_backup.sh`. Retention: its section `Remote Retention`.
- The script's service list must equal the `BackupFacet` inventory. `common/tests/test_host_backup_script.py` checks both directions.
- The rclone credentials are in 1Password item `bootstrap/gdrive` (field `rclone_conf`). Do not commit them. On a fresh host:
  `op item get "bootstrap/gdrive" --vault "Infra2" --fields "rclone_conf" > ~/.config/rclone/rclone.conf`.

The host runs the script from the `/opt/infra2` checkout through a symlink:
`/usr/local/sbin/infra2-host-backup.sh -> /opt/infra2/tools/host_backup.sh`. The
script never updates the checkout. A move of the checkout is a production change (Root section `Production reservation`).
The checkout moves to the approved commit by a fast-forward merge. After the move, confirm the checkout:

```bash
git -C /opt/infra2 status --short   # must print nothing
git -C /opt/infra2 merge --ff-only <approved-sha>
git -C /opt/infra2 rev-parse HEAD   # must print <approved-sha>
readlink -f /usr/local/sbin/infra2-host-backup.sh   # /opt/infra2/tools/host_backup.sh
```

Then check the next off-host manifest with SOP-004.

Scheduled on the host via crontab:

```cron
# Weekly backups (Sundays 03:30 UTC, rolling 60d window)
30 3 * * 0 BACKUP_REMOTE=gdrive-backup:infra2 BACKUP_TIER=weekly /usr/local/sbin/infra2-host-backup.sh >> /var/log/infra2-backup.log 2>&1
45 3 * * 0 BACKUP_REMOTE=gdrive-backup:infra2 BACKUP_TIER=weekly ENV_SUFFIX=-staging /usr/local/sbin/infra2-host-backup.sh >> /var/log/infra2-backup-staging.log 2>&1

# Quarterly long-term snapshots (04:00 UTC on Jan 1, Apr 1, Jul 1, Oct 1, 2-year retention)
0 4 1 1,4,7,10 * BACKUP_REMOTE=gdrive-backup:infra2 BACKUP_TIER=quarterly /usr/local/sbin/infra2-host-backup.sh >> /var/log/infra2-backup-quarterly.log 2>&1
```

### SOP-006A: Off-host restore rehearsal

Backups are not considered durable until the latest off-host artifact has been
restored into a disposable target and checked. Flags: `tools/run_restore_rehearsal.py --help`.
Safety guards: `common/backup/rehearsal.py`.

- Domain checks: current: `common.backup.restore_rehearsal_cli._build_rehearsal_invariants` holds the table checks of each App database; target: each App publishes its checks in its SDK manifest (Standing decisions D1, Workspace tier).

Schedule, as installed in root's crontab on the host:

```cron
15 4 * * 0 cd /opt/infra2 && git pull -q origin main && PYTHONPATH=. python3 tools/run_restore_rehearsal.py --service-id all >> /var/log/infra2-backup-restore-rehearsal.log 2>&1
```

- Checkout: current: this cron runs `git pull -q origin main`, and a local edit in `/opt/infra2` stops that pull; target: the checkout moves only to an approved commit (SOP-006; Standing decisions D5, Workspace tier).
- The watchdog signal `infra2-restore-rehearsal` reads this log: `common/observability/out_of_band_watchdog.py`.

### SOP-006B: VPS 全灭后的整机恢复演练与 RTO 计时

A one-database rehearsal (SOP-006A) is not a whole-host RTO. The RTO stays unknown until the first whole-host drill passes.
The recovery point is the last off-host archive that passed the byte and SHA256 checks. Without a verified WAL or PITR path, do not claim a shorter RPO.

1. **宣告与隔离**：记下故障宣告时刻 `t0`、受影响环境、最后一次成功的异地
   manifest 和故障主机状态。若旧主机仍可写，先阻止双写；保留其磁盘和日志取证，
   不在旧机上清理 `/data`。演练在与生产隔离的新 VPS 上进行，不切生产 DNS。
2. **重建信任根与控制面**：从 1Password 取得 SSH、rclone crypt、Vault 所需的
   现有凭据，从 GitHub 固定一个 infra2 commit；按 bootstrap 顺序恢复主机、
   Dokploy、1Password Connect、Vault 与 IaC Runner。不得从已失效主机上的 Vault
   寻找唯一解封材料，也不得把任何凭据写进仓库或演练日志。
3. **恢复数据**：分别选择 Production/Staging 的最新合格 off-host manifest，
   用 SOP-004 验证覆盖、时间、字节和 SHA256。先用 SOP-006A 在隔离容器里证明
   Postgres 归档能还原；其余服务逐项按 `BackupFacet.restore_command` 规划并验证。
   缺项或失败项记为恢复失败，不能用其他环境的较新 manifest 顶替。
4. **Rebuild and accept**: Start the platform and the Apps in dependency order. Check each state archive, the Vault and secret supply,
   the database invariants, the public probes and the alert path. Record `t1` only when all data and services pass.
   The drill does not switch production DNS or traffic. That switch is a separate production change (Root section `Production reservation`).
5. **记录实测**：整机 `RTO=t1-t0`；按每个状态服务分别记录
   `RPO=故障时刻-该服务最后可恢复归档的生成时刻`。留存新主机规格、代码 SHA、
   manifest URI/校验摘要、各阶段起止时刻、失败及人工步骤。

实际恢复命令须先在隔离目标逐项验证，再写入服务级 runbook；不可将声明中的 `restore_command` 当作已经实测。

### SOP-007: 服务因 vault-agent 缺凭证崩溃 (re-provision AppRole)

- **Trigger**: the `vault-agent` of a service restarts again and again with the missing-credentials message of `common/deploy/compose_rules.py`. The app container stays `created` or `unhealthy`.
- **Recovery**: run `vault.setup-approle --deploy` for that service: [db.vault-integration.md](./db.vault-integration.md#sop-002).
- **Fallback when Dokploy cannot redeploy**: write the role id and a new secret id into the `.env` of the service. Then run `docker compose -p <project> -f <compose> up -d` on the host.
  After Dokploy recovers, and while no deploy or preview runs, run `vault.setup-approle --deploy` again for the same service.
- In production, each step is a production change (Root section `Production reservation`).
- **Verify**: the `vault-agent` is `healthy`, the app container runs, and the health route of the service returns 200.

## 5. 验证与测试 (The Proof)

Proof files: key `ops.recovery` in [`MANIFEST.yaml`](MANIFEST.yaml), plus `common/tests/test_host_backup_script.py` and `common/tests/test_run_restore_rehearsal.py`.
