"""SigNoz observability tasks for every catalog; bodies: common/observability/apply_tasks.py.

The loader registers them as ``fr-observability.shared``. The workflows and the merge gate
(``DEPLOY_MARKERS``) name that namespace, so it keeps its first name.

uv run python -m invoke fr-observability.shared.print-alerts      # offline payloads
uv run python -m invoke fr-observability.shared.apply-alerts      # production apply
uv run python -m invoke fr-observability.shared.verify-alert-routing
"""

from invoke import task

from common import observability_dashboards
from common.observability.apply_tasks import make_observability_tasks

#: The ``source`` label of every managed rule in live SigNoz. Prune and verify find the
#: managed rules by it, so a new value would orphan every rule that carries this one.
MANAGED_ALERT_SOURCE = "infra2/finance_report-alerts"

_bodies = make_observability_tasks(
    catalog=observability_dashboards,
    managed_alert_source=MANAGED_ALERT_SOURCE,
    task_namespace="fr-observability.shared",
)
print_alerts = task(_bodies["print_alerts"])
print_dashboard = task(_bodies["print_dashboard"])
apply_alerts = task(_bodies["apply_alerts"])
apply_dashboard = task(_bodies["apply_dashboard"])
verify_dashboard = task(_bodies["verify_dashboard"])
verify_alert_routing = task(_bodies["verify_alert_routing"])
test_alert_channel = task(_bodies["test_alert_channel"])
