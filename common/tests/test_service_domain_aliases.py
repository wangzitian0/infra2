"""service_domain and get_service_url keep the preview alias token (infra2-sdk#105)."""

from __future__ import annotations

import pytest

from common.core.environ import get_service_url, service_domain


def _env(name: str) -> dict[str, str]:
    return {"ENV": name, "INTERNAL_DOMAIN": "zitian.party"}


@pytest.mark.parametrize(
    ("env_name", "expected"),
    [
        ("production", "report.zitian.party"),
        ("staging", "report-staging.zitian.party"),
        ("branch-main", "report-branch-main.zitian.party"),
        ("branch_main", "report-branch-main.zitian.party"),
        ("canary_preview", "report-canary-preview.zitian.party"),
        ("preview", "report-preview.zitian.party"),
        ("dev_sandbox", "report-preview.zitian.party"),
        # Not a slot: a retired alias kind (#2321) and a branch kind with no slug.
        ("pr-5", "report-preview.zitian.party"),
        ("branch-", "report-preview.zitian.party"),
    ],
)
def test_service_domain_keeps_the_preview_alias_token(
    env_name: str, expected: str
) -> None:
    assert service_domain("report", _env(env_name)) == expected


def test_get_service_url_keeps_the_preview_alias_token() -> None:
    url = get_service_url("portal", env=_env("branch_main"))
    assert url.startswith("https://")
    assert "-branch-main." in url
    assert "-preview." not in url
