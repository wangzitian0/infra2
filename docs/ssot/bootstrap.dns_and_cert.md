# DNS 与证书自动化 SSOT

> **Scope**: Cloudflare DNS records and Cloudflare SSL settings of the bootstrap domains. Proofs: `docs/ssot/MANIFEST.yaml`, key `bootstrap.dns_and_cert`.

## 1. 真理来源 (The Source)

| Fact | Upstream |
|------|----------|
| Tasks, default records, SSL defaults, cooldown | `bootstrap/02.dns_and_cert/tasks.py` (`invoke --help dns-and-cert.<task>`) |
| Procedures and the manual fallback | [`bootstrap/02.dns_and_cert/README.md`](../../bootstrap/02.dns_and_cert/README.md) |
| Cloudflare token, zone and record list | 1Password item `bootstrap/cloudflare`; key list in `bootstrap/02.dns_and_cert/.env.example` |
| `VPS_HOST` and `INTERNAL_DOMAIN` | 1Password item `init/env_vars` |
| Domain layers, Traefik routes, edge and origin certificates | [platform.domain.md](./platform.domain.md) |
| Dokploy domains before a compose deploy | `common/deploy/dokploy_adapter.py` (`ensure_compose_domains`) |

## 3. 设计约束 (Dos & Don'ts)

- Change the records and the target IP in 1Password (`CF_RECORDS`, `VPS_HOST`), then run the task again.
- After an emergency change in the Cloudflare UI, write the change back to 1Password or to the code.
- Do not set the Cloudflare SSL mode to Full (Strict). Traefik HTTP-01 certificate requests can then fail. That mode needs DNS-01 or an Origin CA certificate.
- A domain change made by hand in the Dokploy UI needs a redeploy ([bootstrap.nodep.md](./bootstrap.nodep.md)).

### App zones

- An App domain outside `INTERNAL_DOMAIN` is a separate Cloudflare zone on the same VPS. `CF_RECORDS` covers the default zone only.
- Give the zone and its records, for example: `invoke dns-and-cert.apply --domain=truealpha.club --records="*,@"`.
- The `ssl` task changes the default zone only. Set the SSL/TLS mode of an App zone in the Cloudflare console.
- Do not change the mail records of an App zone (`MX`, SendGrid `CNAME`, DKIM, SPF, DMARC). This automation does not manage them.

## 5. 验证与测试 (The Proof)

- Automated proofs: `docs/ssot/MANIFEST.yaml`, key `bootstrap.dns_and_cert`.
- Manual check of DNS and HTTPS: `invoke dns-and-cert.verify`.
