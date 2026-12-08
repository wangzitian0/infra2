# [Topic Name] SSOT

> **SSOT Key**: `topic.unique_key` (register it in [`MANIFEST.yaml`](./MANIFEST.yaml)).
> **Scope**: one sentence that tells which facts this file holds.

A topic file holds only the facts that no other place holds (`AGENTS.md`, "Core mandatory principles"). For each other fact, write the name of its upstream, not its value.

## 1. Sources

| Fact | Upstream |
|---|---|
| Service definition | `path/to/compose.yaml` |
| Deploy task | `path/to/deploy.py` |
| Procedure | The skill, or `python -m tools.<tool> --help` |
| Value (port, limit, budget) | The constant and its file |
| Live state | `python -m tools.harness status --fetch --online` |
| History and reasons | Git history and issues |

## 2. Facts held here

- Write each fact as a sentence that a probe or a test can prove false.
- When the code does not yet do what the owner decided, write "current: <what the code does>; target: <the decision> (Standing decisions Dn, Workspace tier)".

## 3. Proof

The `proofs:` list of this key in [`MANIFEST.yaml`](./MANIFEST.yaml).
