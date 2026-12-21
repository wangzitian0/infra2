"""The 1Password vault is named by one id constant, never by its renameable name."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from common.security import backends, store, supply

REPO = Path(__file__).resolve().parents[2]
_NAMED = re.compile(
    r"(--vault[= ]\"?Infra2\b|op://Infra2/|vault get Infra2\b|OP_VAULT=\"Infra2\")"
)


def test_one_constant_feeds_every_vault_reference():
    assert re.fullmatch(r"[a-z0-9]{26}", backends.OP_VAULT_ID)
    assert store.OpSecrets.VAULT == backends.OP_VAULT_ID
    assert supply.ONEPASSWORD_VAULT == backends.OP_VAULT_ID
    calls: list[list[str]] = []
    ok = subprocess.CompletedProcess(["op"], 0, stdout='{"fields": []}', stderr="")
    backends.OnePasswordBackend(runner=lambda argv, **_: calls.append(argv) or ok).read(
        "x"
    )
    assert f"--vault={backends.OP_VAULT_ID}" in calls[0]


def test_no_tracked_source_or_doc_names_the_vault():
    files = subprocess.run(
        ["git", "ls-files", "*.py", "*.sh", "*.md", "*.yml", "*.yaml"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    hits = [
        f"{f}:{n}"
        for f in files
        if f != "common/tests/test_op_vault_id.py"
        for n, line in enumerate((REPO / f).read_text(encoding="utf-8").splitlines(), 1)
        if _NAMED.search(line)
    ]
    assert not hits, f"name the vault by OP_VAULT_ID, not by name: {hits}"
