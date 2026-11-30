"""Todo canary service shared tasks"""

from invoke import task
from common.common import check_service
from common.deploy.canary_pin import primary_canary_slot


@task
def status(c):
    """Check local todo canary status"""
    return check_service(
        c,
        primary_canary_slot().container_prefix,
        "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')\"",
    )
