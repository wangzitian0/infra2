"""Fail-closed App retirement (Dokploy, Vault, Postgres, S3, Authentik, DNS)."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from contextlib import nullcontext
import httpx
from invoke import task
from common import console as con
from common.core import environ as env_m
from common.deploy import dokploy_client as dk_m
from common.deploy import instance_names as ins_m
from common.deploy import shared_stores as ss
from common.security import store as st_m


def _req(hc: httpx.Client, m: str, u: str, **kw) -> dict:
    r = hc.request(m, u, **kw)
    if m == "DELETE" and r.status_code == 404:
        return {}
    if r.status_code >= 400:
        raise RuntimeError(f"{m} {u} ({r.status_code}): {r.text[:80]}")
    return r.json() if r.content else {}


def _hc(cli, url: str, tok: str, k: str = "Authorization", p: str = "Bearer "):
    return nullcontext(cli) if cli else httpx.Client(base_url=url, headers={k: p + tok})


def _sec(rd, p: str, s: str, ev: str) -> dict:
    try:
        return rd(p, s, ev)
    except st_m.VaultSecrets.VaultSecretNotFoundError:
        return {}


def _vps(ctx, cmd: str, sql: str = "") -> None:
    st = ss._WholeText(sql) if sql else None
    r = ss._run_on_vps(ctx[0], ctx[1], cmd, on_host=ctx[2], in_stream=st)
    if getattr(r, "failed", False):
        raise RuntimeError((getattr(r, "stderr", "") or "vps cmd failed").strip())


def retire_app(c=None, *, app="", env=None, purge_data=False, dry_run=False, **deps):
    """Fail-closed teardown of an App instance from harness/apps.yaml."""
    ev = env or os.getenv("DEPLOY_ENV") or os.getenv("INFRA_ENVIRONMENT")
    ev = "production" if ev == "prod" else ev
    if not app or ev not in ("production", "staging"):
        raise ValueError("App id and env (staging or production) are required")
    if not st_m.check_op_signed_in(deps.get("op_runner", subprocess.run)):
        raise RuntimeError("Preflight failed: 1Password CLI not signed in")
    row, e = deps.get("row") or ins_m.app_row(app), dict(env_m.get_env(ev))
    dom = str(e.get("INTERNAL_DOMAIN") or env_m.infra_domain())
    nm = ins_m.instance_names(row, ev, platform_domain=dom)
    if "*" in nm.host:
        raise ValueError(f"Refusing wildcard DNS record: {nm.host!r}")
    rd, ctx = deps.get("secrets_reader", st_m.get_secrets), (c, e, deps.get("on_host"))
    app_s = _sec(rd, row.id, "app", nm.vault_env)
    ak = str(app_s.get("S3_ACCESS_KEY") or "").strip()
    bkt = str(app_s.get("S3_BUCKET") or "").strip()
    if purge_data and ak and not bkt:
        bkt = nm.bucket
    dk = deps.get("dokploy_client") or dk_m.get_dokploy()
    comps = [
        x
        for o in row.owners
        if (x := dk.find_compose_by_name(nm.dokploy_compose(o), row.id, ev))
    ]
    if ev == "staging":
        pr = next((p for p in dk.list_projects() if p.get("name") == row.id), {})
        for pe in pr.get("environments", []):
            for x in pe.get("compose", []) if pe.get("name") == "preview" else ():
                if str(x.get("name", "")).startswith(f"{row.preview_slug}-"):
                    comps.append(x)
    pols = [nm.vault_policy(o) for o in row.owners]
    pg, s3 = row.stores.get("postgres") == "shared", bool(ak or bkt)
    dkn = [str(x.get("name") or "") for x in comps]
    res = {"app": row.id, "env": ev, "dokploy": dkn, "vault": pols}
    res |= {"postgres": pg, "s3": s3, "authentik": True, "dns_deleted": 0}
    if dry_run:
        return res
    for cp in comps:
        if not cp.get("composeId"):
            raise RuntimeError(f"Compose {cp.get('name')!r} missing composeId")
        dk.delete_compose(cp["composeId"], delete_volumes=purge_data)
    vt = deps.get("vault_token") or os.getenv("VAULT_ROOT_TOKEN")
    vt = str(vt or os.getenv("VAULT_TOKEN") or e.get("VAULT_ROOT_TOKEN") or "")
    if not vt:
        raise RuntimeError("VAULT_TOKEN / VAULT_ROOT_TOKEN required")
    vu = str(e.get("VAULT_ADDR") or f"https://vault.{dom}").rstrip("/")
    with _hc(deps.get("vault_client"), vu, vt, "X-Vault-Token", "") as hc:
        for o, pol in zip(row.owners, pols, strict=True):
            _req(hc, "DELETE", f"/v1/auth/approle/role/{pol}")
            _req(hc, "DELETE", f"/v1/sys/policies/acl/{pol}")
            if purge_data:
                _req(hc, "DELETE", f"/v1/secret/metadata/{nm.vault_path(o)}")
    if pg:
        db, rl = nm.database, nm.database_role
        if not (ss._PG_IDENTIFIER.fullmatch(db) and ss._PG_IDENTIFIER.fullmatch(rl)):
            raise ValueError(f"Unsafe Postgres identifier(s): {db!r}, {rl!r}")
        sql = (
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename="
            f"'{rl}' AND pid<>pg_backend_pid();\nDO $$ BEGIN IF EXISTS (SELECT 1 "
            f"FROM pg_roles WHERE rolname='{rl}') THEN EXECUTE 'ALTER ROLE {rl} "
            f"NOLOGIN'; END IF; END $$;\n"
        )
        if purge_data:
            sql += f"DROP DATABASE IF EXISTS {db};\nDROP ROLE IF EXISTS {rl};\n"
        pgc = env_m.with_env_suffix("platform-postgres", e)
        _vps(ctx, f"docker exec -i {pgc} psql -U postgres -v ON_ERROR_STOP=1 -q", sql)
    if s3:
        cr = deps.get("s3_creds_fn", ss._s3_root_credentials)(ev)
        if not cr:
            raise RuntimeError(f"S3 root creds missing in platform/{ev}/s3")
        ctr = shlex.quote(env_m.with_env_suffix("platform-s3", e))
        al = {"url": "http://127.0.0.1:9000", "api": "s3v4", "path": "auto"}
        al |= {"accessKey": cr[0], "secretKey": cr[1]}
        cmd = f"docker exec -i {ctr} mc alias import local /dev/stdin"
        _vps(ctx, cmd, json.dumps(al))
        qpol = shlex.quote(
            "".join(c if c.isalnum() else "_" for c in bkt) + "_readwrite"
        )
        op, qak = ("remove" if purge_data else "disable"), shlex.quote(ak)
        cmds = [f"mc admin user {op} local {qak}"] if ak else []
        if purge_data and bkt:
            if ak:
                cmds.append(f"mc admin policy remove local {qpol} || true")
            cmds.append(f"mc rb --force local/{shlex.quote(bkt)}")
        if cmds:
            _vps(ctx, f"docker exec {ctr} sh -c {shlex.quote(' && '.join(cmds))}")
    ak_s = _sec(rd, "platform", "authentik", nm.vault_env)
    ak_t = str(ak_s.get("root_token") or ak_s.get("api_token") or "")
    sso = env_m.service_domain("sso", {**e, "ENV": ev})
    if not sso or not ak_t:
        raise RuntimeError("SSO host and Authentik root_token required")
    slug = f"{row.dash}{'' if ev == 'production' else f'-{ev}'}"
    with _hc(deps.get("authentik_client"), f"https://{sso}", ak_t) as hc:
        _req(hc, "DELETE", f"/api/v3/core/applications/{slug}/")
        for p, qp, v in (
            ("/api/v3/providers/proxy/", {"name": f"{slug}-proxy"}, f"{slug}-proxy"),
            (
                "/api/v3/policies/expression/",
                {"search": f"{slug}-require-"},
                f"{slug}-require-",
            ),
        ):
            for it in _req(hc, "GET", p, params=qp).get("results", []):
                cur = str(it.get("name", ""))
                if cur == v or (v.endswith("-") and cur.startswith(v)):
                    _req(hc, "DELETE", f"{p}{it['pk']}/")
    cf = deps.get("op_factory", st_m.OpSecrets)(item="bootstrap/cloudflare")
    cf_t = os.getenv("CF_API_TOKEN") or cf.get("CF_API_TOKEN")
    if not cf_t:
        raise RuntimeError("CF_API_TOKEN required")
    dz = os.getenv("CF_ZONE_NAME") or cf.get("CF_ZONE_NAME") or dom
    zn = row.domain or dz
    zid = (os.getenv("CF_ZONE_ID") or cf.get("CF_ZONE_ID")) if zn == dz else None
    with _hc(deps.get("cf_client"), "https://api.cloudflare.com/client/v4", cf_t) as hc:
        if not zid:
            zs = _req(hc, "GET", "/zones", params={"name": zn}).get("result")
            if not zs:
                raise RuntimeError(f"Zone not found: {zn!r}")
            zid = zs[0]["id"]
        recs = _req(hc, "GET", f"/zones/{zid}/dns_records", params={"name": nm.host})
        for r in recs.get("result") or []:
            rn = str(r.get("name", ""))
            if rn == nm.host and not rn.startswith("*."):
                _req(hc, "DELETE", f"/zones/{zid}/dns_records/{r['id']}")
                res["dns_deleted"] += 1
    con.info(f"Retired {row.id} ({ev}, purge={purge_data})")
    return res


@task(name="offboard")
def offboard_task(c, app, env=None, purge_data=False, dry_run=False):
    """Fail-closed App retirement (Dokploy, Vault, Postgres, S3, Authentik, DNS)."""
    retire_app(c, app=app, env=env, purge_data=purge_data, dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Fail-closed App Retirement CLI")
    p.add_argument("app")
    p.add_argument("--env", required=True)
    for opt in ("--purge-data", "--dry-run"):
        p.add_argument(opt, action="store_true")
    try:
        retire_app(**vars(p.parse_args(argv)))
        return 0
    except Exception as exc:  # noqa: BLE001
        con.error(f"App retirement failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
