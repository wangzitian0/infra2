"""
IaC Runner Deployment

GitOps webhook service for automatic infrastructure sync.
"""

from types import SimpleNamespace
from common.common import check_service
from common.deploy.deployer import Deployer, make_tasks
from common.core.facets import BackupFacet, SecretsFacet


class IaCRunnerDeployer(Deployer):
    """Deployer for IaC Runner service."""

    service = "iac_runner"  # Use underscore for Vault path compatibility
    compose_path = "bootstrap/06.iac_runner/compose.yaml"
    data_path = "/data/bootstrap/iac-runner"

    # Backup facts (#542): the backup inventory derives from these (formerly
    # the ops.backup-inventory YAML, deleted). bootstrap/1password and
    # bootstrap/vault have no deploy.py of their own, so their entries are
    # declared HERE with explicit service_id/data_path overrides — this file is
    # the bootstrap plane's single declaration point (same convention as the
    # SecretsFacet/ProbeFacet out-of-registry declarations).
    backups = (
        BackupFacet(
            method="filesystem_archive",
            restore_command="restore IaC Runner workspace cache; service can reclone if missing.",
        ),
        BackupFacet(
            service_id="bootstrap/1password",
            data_path="/data/bootstrap/1password",
            method="encrypted_filesystem_archive",
            restore_command="restore 1Password Connect data directory from the selected off-host archive.",
        ),
        BackupFacet(
            service_id="bootstrap/vault",
            data_path="/data/bootstrap/vault",
            method="vault_file_storage_archive",
            restore_command="restore Vault file storage, then unseal with operator-held recovery material.",
        ),
    )
    project = "bootstrap"

    # Webhook secret
    secret_key = "WEBHOOK_SECRET"

    # Simple public route owned by Dokploy Domains.
    subdomain = "iac"
    service_port = 8080
    service_name = "iac-runner"  # Docker service name keeps hyphen

    # Vault self-refresh facts (#542). The bootstrap plane is outside the
    # registry deploy fan-out, but this deploy.py is still the single
    # declaration point for iac_runner's facets — read by
    # common.service_registry.bootstrap_facet_attrs() via the same fail-closed
    # AST reader. AppRole auth (#369, completing #257/#259): vault-agent uses
    # VAULT_ROLE_ID + VAULT_SECRET_ID (Dokploy-injected, NOT 1Password); P0
    # anti-cycle invariants preserved — see docs/ssot/bootstrap.iac_runner.md
    # §6.4. Parameterized via ${ENV_SUFFIX} for isolated staging/prod runners.
    secrets = (
        SecretsFacet(
            vault_agent_container="iac-runner-vault-agent${ENV_SUFFIX}",
            app_containers=("iac-runner${ENV_SUFFIX}",),
            auth_method="approle",
        ),
    )


def _check_status(c):
    """Check IaC Runner health status."""
    return check_service(c, "iac-runner", "curl -sf http://localhost:8080/health")


_tasks = make_tasks(IaCRunnerDeployer, SimpleNamespace(status=_check_status))
status = _tasks["status"]
sync = _tasks["sync"]
