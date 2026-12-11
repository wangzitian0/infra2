"""Daily read-only TrueAlpha Production surface smoke check (no secrets)."""

from __future__ import annotations

import pytest

from common.observability.truealpha_prod_surface import (
    DEFAULT_TRUEALPHA_PROD_URL,
    verify_truealpha_prod_surface,
)


@pytest.mark.smoke
@pytest.mark.e2e
def test_truealpha_production_surface_readonly() -> None:
    """Verify https://truealpha.club /api/health freshness/verdicts and /api/mcp/ -> 401."""
    problems = verify_truealpha_prod_surface(DEFAULT_TRUEALPHA_PROD_URL)
    assert not problems, "\n".join(problems)
