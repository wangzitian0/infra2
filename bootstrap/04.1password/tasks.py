"""
1Password Connect deployment automation tasks
Uses common/ system for consistent environment and console utilities.
Bootstrap layer uses 1Password for secrets, not Vault.
"""

import json
import sys
import time
from invoke import task
from common.core.environ import get_env
from common.security.backends import OP_VAULT_ID
from common.console import (
    header,
    success,
    error,
    warning,
    info,
    prompt_action,
    run_with_status,
)
from common.deploy.deployer import Deployer, make_tasks

shared_tasks = sys.modules.get("bootstrap.04.1password.shared")

CONNECT_CREDENTIALS_ITEM = "infra2.0 Credentials File"
CONNECT_TOKEN_ITEM = "infra2.0 Access Token: infra2.0"


class OnePasswordDeployer(Deployer):
    """1Password Connect deployer using common/ system"""

    service = "1password"
    compose_path = "bootstrap/04.1password/compose.yaml"
    data_path = "/data/bootstrap/1password"
    uid = "999"
    gid = "999"
    chmod = "700"

    # Domain configuration via Dokploy API
    subdomain = "op"
    service_port = 8080
    service_name = "op-connect-api"
    connect_token_item = CONNECT_TOKEN_ITEM

    @classmethod
    def _upload_credentials(cls, c) -> bool:
        """Upload credentials from 1Password to server."""
        e = cls.env()
        ssh_user = e.get("VPS_SSH_USER") or "root"
        header("1Password credentials", "Uploading from 1Password CLI")
        cmd = (
            f"op document get {json.dumps(CONNECT_CREDENTIALS_ITEM)} --vault {OP_VAULT_ID} "
            f"| ssh {ssh_user}@{e['VPS_HOST']} "
            f"'cat > {cls.data_path}/1password-credentials.json && chown {cls.uid}:{cls.gid} {cls.data_path}/1password-credentials.json'"
        )
        result = c.run(cmd, warn=True)
        if not result.ok:
            error("Upload failed", "Ensure 1Password CLI is configured")
            return False
        success("Credentials uploaded")
        return True

    @classmethod
    def env(cls):
        return get_env()

    @classmethod
    def _connect_internal_request(cls, c, path: str, timeout: int = 20):
        e = cls.env()
        ssh_user = e.get("VPS_SSH_USER") or "root"
        remote = (
            "read -r token; "
            "docker run --rm -i --network dokploy-network curlimages/curl:8.10.1 "
            f"-sS --max-time {timeout} "
            '-H "Authorization: Bearer ${token}" '
            f'"http://op-connect-api:8080{path}"'
        )
        return c.run(
            "op item get "
            f"'{cls.connect_token_item}' "
            f"--vault {OP_VAULT_ID} --fields label=credential --reveal "
            f"| ssh {ssh_user}@{e['VPS_HOST']} {json.dumps(remote)}",
            hide=True,
            warn=True,
        )

    @classmethod
    def _connect_internal_health(cls, c, timeout: int = 10):
        e = cls.env()
        ssh_user = e.get("VPS_SSH_USER") or "root"
        remote = (
            "docker run --rm --network dokploy-network curlimages/curl:8.10.1 "
            f"-sS --max-time {timeout} http://op-connect-api:8080/health"
        )
        return c.run(
            f"ssh {ssh_user}@{e['VPS_HOST']} {json.dumps(remote)}",
            hide=True,
            warn=True,
        )

    @staticmethod
    def _health_has_active_sync(raw: str) -> bool:
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return False
        statuses = {
            item.get("service"): item.get("status")
            for item in body.get("dependencies", [])
        }
        return (
            statuses.get("sqlite") == "ACTIVE"
            and statuses.get("sync") == "ACTIVE"
            and statuses.get("1Password") == "ACTIVE"
        )

    @classmethod
    def _initialize_connect_sync(cls, c) -> bool:
        result = cls._connect_internal_request(c, "/v1/vaults")
        if not result.ok:
            error(
                "1Password Connect authenticated initialization failed",
                "The Connect API token must match the deployed credentials file.",
            )
            return False

        for attempt in range(1, 13):
            health = cls._connect_internal_health(c)
            if health.ok and cls._health_has_active_sync(health.stdout):
                success("1Password Connect sync is active")
                return True
            info(f"Waiting for 1Password Connect sync ({attempt}/12)")
            time.sleep(5)

        error(
            "1Password Connect sync did not become active",
            "Check for TOKEN_NEEDED, stale Connect API token, or mismatched credentials file.",
        )
        return False

    @classmethod
    def pre_compose(cls, c) -> bool:
        """Prepare data directory and upload credentials"""
        if not cls._prepare_dirs(c):
            return False
        if not cls._upload_credentials(c):
            return False

        success("pre-compose complete")
        return True

    @classmethod
    def composing(cls, c, env_vars: dict = None) -> bool:
        """Deploy in Dokploy (automated).

        A plain compose file uses the GitHub provider. A raw-eligible ``x-infra2`` file
        uploads its compiled text with ``upsert_raw_compose`` (infra2#1822). An
        ``x-infra2`` file that is not raw-eligible fails before any API call.
        """
        if not isinstance(env_vars, dict):
            from common.core.environ import get_env

            env_vars = get_env()

        # Import shared constants
        from common.core.constants import GITHUB_BRANCH, GITHUB_OWNER, GITHUB_REPO

        e = cls.env()
        header("1Password composing", "Deploy in Dokploy (automated)")

        try:
            from common.deploy.compose_compile import SOURCE_RAW, load_stack
            from common.deploy.dokploy_client import ensure_project, get_dokploy

            # Repository-relative: the result does not depend on the cwd.
            stack = load_stack(cls.compose_path)
            raw = stack.source_type == SOURCE_RAW
            # Ensure project exists
            domain = env_vars.get("INTERNAL_DOMAIN")
            host = f"cloud.{domain}" if domain else None

            project_id, env_id = ensure_project(
                "bootstrap", "Bootstrap infrastructure services", host=host
            )
            if not env_id:
                error("Failed to get environment ID")
                return False

            info(f"Project: bootstrap (env: {env_id})")

            # Deploy compose using GitHub provider
            client = get_dokploy(host=host)
            existing = client.find_compose_by_name("1password-connect", "bootstrap")

            # GitHub repository info
            compose_path = cls.compose_path

            if raw:
                from common.deploy.dokploy_adapter import upsert_raw_compose

                env_content = "\n".join(
                    [f"{k}={v}" for k, v in env_vars.items() if v is not None]
                )
                compose_id = upsert_raw_compose(
                    client,
                    service_name="1password-connect",
                    project_name="bootstrap",
                    env_id=env_id,
                    compose_file=stack.compiled,
                    effective_env=env_content,
                    existing=existing,
                    raw_env_str=env_content,
                    log_info=info,
                    app_name="bootstrap-1password",
                )
                return cls._ensure_domain_and_deploy(client, compose_id, domain)

            # Get GitHub provider ID
            github_id = client.get_github_provider_id()
            if not github_id:
                raise ValueError(
                    "No GitHub provider configured in Dokploy. Please add one in Settings -> Git Providers."
                )

            info(f"Using GitHub provider: {github_id}")

            if existing:
                compose_id = existing["composeId"]
                info("Updating existing compose service")
                client.update_compose(
                    compose_id,
                    source_type="github",
                    githubId=github_id,
                    repository=GITHUB_REPO,
                    owner=GITHUB_OWNER,
                    branch=GITHUB_BRANCH,
                    composePath=compose_path,
                )
            else:
                info("Creating new compose service with GitHub provider")
                result = client.create_compose(
                    environment_id=env_id,
                    name="1password-connect",
                    app_name="bootstrap-1password",
                    source_type="github",
                    githubId=github_id,
                    repository=GITHUB_REPO,
                    owner=GITHUB_OWNER,
                    branch=GITHUB_BRANCH,
                    composePath=compose_path,
                )
                compose_id = result["composeId"]

            # Update environment variables
            info("Updating environment variables (from common)")
            env_content = "\n".join(
                [f"{k}={v}" for k, v in env_vars.items() if v is not None]
            )
            client.update_compose(compose_id, env=env_content)
            return cls._ensure_domain_and_deploy(client, compose_id, domain)

        except Exception as ex:
            error(f"Deployment failed: {ex}")
            warning("Falling back to manual deployment")
            prompt_action(
                "Deploy in Dokploy manually",
                [
                    f"Access: https://cloud.{e['INTERNAL_DOMAIN']}",
                    "Project: bootstrap",
                    f"Compose: {cls.compose_path}",
                    "Click Deploy",
                ],
            )
            return False

    @classmethod
    def _ensure_domain_and_deploy(cls, client, compose_id: str, domain) -> bool:
        # Configure domain via Dokploy API (using ensure_domains for idempotency)
        if cls.subdomain and cls.service_port:
            domain_host = f"{cls.subdomain}.{domain}"
            info(f"Ensuring domain: {domain_host}")

            desired_domains = [
                {"host": domain_host, "port": cls.service_port, "https": True}
            ]
            result = client.ensure_domains(
                compose_id=compose_id,
                desired_domains=desired_domains,
                service_name=cls.service_name,
            )

            if result["created"] > 0:
                success(f"Domain configured: https://{domain_host}")
            elif result["skipped"] > 0:
                info(f"Domain already configured: {domain_host}")

        info(f"Deploying compose (ID: {compose_id})")
        client.deploy_compose(compose_id)

        success("1Password Connect deployment triggered")
        warning("Wait 1-2 minutes for containers to start")
        return True

    @classmethod
    def post_compose(cls, c, shared_tasks=None) -> bool:
        """Verify deployment"""
        e = cls.env()
        header("1Password post-compose", "Verifying")

        if not cls._initialize_connect_sync(c):
            return False

        result = c.run(f"curl -s https://op.{e['INTERNAL_DOMAIN']}/health", warn=True)
        if result.ok and "1Password Connect" in result.stdout:
            success("1Password Connect is healthy")
            return True
        warning("Service may need a few minutes to start")
        return False


if shared_tasks:
    _tasks = make_tasks(OnePasswordDeployer, shared_tasks)
    status = _tasks["status"]


@task
def setup(c):
    """Full 1Password Connect setup - skips if healthy."""
    if shared_tasks:
        result = shared_tasks.status(c)
        if result.get("is_ready"):
            success("1password already healthy - skipping")
            return
    if OnePasswordDeployer.pre_compose(c):
        OnePasswordDeployer.composing(c)
        OnePasswordDeployer.post_compose(c, shared_tasks)


@task
def prepare(c):
    """Prepare 1Password data directory"""
    OnePasswordDeployer._prepare_dirs(c)


@task
def upload_credentials(c):
    """Upload 1Password credentials file"""
    OnePasswordDeployer._upload_credentials(c)


@task(pre=[prepare])
def deploy(c):
    """Deploy 1Password Connect to Dokploy"""
    OnePasswordDeployer.composing(c)


@task(pre=[deploy])
def verify(c):
    """Verify 1Password Connect functionality"""
    OnePasswordDeployer.post_compose(c)


@task
def fix_permissions(c):
    """Fix database permission issues"""
    e = get_env()
    ssh_user = e.get("VPS_SSH_USER") or "root"
    run_with_status(
        c,
        f"ssh {ssh_user}@{e['VPS_HOST']} 'chmod 750 /data/bootstrap/1password'",
        "Fix permissions",
    )
