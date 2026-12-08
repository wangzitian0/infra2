# Bootstrap 组件 SSOT

> **Scope**: the bootstrap components that a script or a person installs: Dokploy, 1Password Connect, Vault and the host firewall. Proofs: `docs/ssot/MANIFEST.yaml`, key `bootstrap.nodep`.

## 1. 真理来源 (The Source)

| Component or fact | Upstream |
|-------------------|----------|
| Directory index | [`bootstrap/README.md`](../../bootstrap/README.md) |
| Dokploy install and upgrade | `bootstrap/01.dokploy_install/tasks.py`; the header of `bootstrap/01.dokploy_install/install_dokploy.sh`; [`bootstrap/01.dokploy_install/README.md`](../../bootstrap/01.dokploy_install/README.md) |
| 1Password Connect: data directory owner and mode, compose env | `bootstrap/04.1password/tasks.py`; [`bootstrap/04.1password/README.md`](../../bootstrap/04.1password/README.md) |
| Vault | `bootstrap/05.vault/compose.yaml`; [`bootstrap/05.vault/README.md`](../../bootstrap/05.vault/README.md) |
| Host firewall rules, Cloudflare IP refresh, commands | `bootstrap/01.dokploy_install/hostfw/` (`hostfw.nft`, the `hostfw.sh` header); `common/tests/test_host_firewall.py` |
| SSH and fail2ban baseline | `bootstrap/01.dokploy_install/host_guard/`; `common/tests/test_sshd_fail2ban_config.py` |
| Container and supply-chain baselines | [compose-security-baseline.json](./compose-security-baseline.json); [supply-chain-baseline.json](./supply-chain-baseline.json); `common/tests/test_compose_security_baseline.py`; `common/tests/test_supply_chain_pins.py` |
| Bootstrap phase and the next step | `invoke local.phase` (`common/core/local_init.py`) |
| Dokploy product documents | [docs.dokploy.com](https://docs.dokploy.com) |

## 4. 设计约束 (Dos & Don'ts)

- Bootstrap must not depend on a Platform service.
- Install from the official install script or from official images.
- Bootstrap aims at a repeatable setup, not at full automation. Each component README holds its manual steps.
- Inject compose variables through the Dokploy API (`common/deploy/dokploy_client.py`). Do not use a local `.env` file or the `.env` file that Dokploy makes.
- Dokploy UI: after a change to Environment, Domain or Traefik settings, click Deploy. Save alone does not apply the change to the running container.

<a id="host-firewall"></a>

### 主机防火墙 (Host firewall) {#host-firewall}

- Do not use UFW. Docker routes the packets of published ports before the UFW chains, so UFW does not block them. `hostfw.nft` filters them in its `forward` chain.
- A single-node swarm needs no external access to its ports. When you add a node, open the swarm ports to node IPs only.
- If a rule change locks out SSH, use the VNC console of the VPS provider.
- After a rule change merges to `main`, run `hostfw.sh install` from a `main` copy, then `hostfw.sh status`. A host change follows Root section `Production reservation`.

## 5. 版本追踪 {#5-版本追踪}

- The install files are the version record: `DOKPLOY_VERSION` in `bootstrap/01.dokploy_install/tasks.py`, `OP_CONNECT_VERSION` in `bootstrap/04.1password/compose.yaml`, and the `hashicorp/vault` image tag in `bootstrap/05.vault/compose.yaml`.
- An upgrade changes the version in the install file. Do not install a version that the file does not name.
- `hostfw.sh status` compares the installed firewall rules with the repository copy.

## 6. 验证与测试 (The Proof)

- Automated proofs: `docs/ssot/MANIFEST.yaml`, key `bootstrap.nodep`.
- Manual health checks: the README of each component (section 1 links them).
- Expected from a host outside Cloudflare: `nc -z -G 5 <VPS_IP> <port>` connects only to a port that `hostfw.nft` opens to all sources.
- Expected from the IaC Runner after a firewall change: `http://dokploy:3000/api/settings.health` returns 401, and SSH to `<VPS_IP>` connects.
