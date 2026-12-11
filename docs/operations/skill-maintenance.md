# Retrieval skill maintenance

The canonical skill is `skills/workmind-retrieval/`. Package that directory for
MCP clients; do not maintain a second independent copy in the repository.
The skill is part of the agent-facing API. It is not a technical authorization
boundary and does not change the live database, index or running containers.

## Required review

For every change to MCP, retrieval, knowledge, source identity, provenance,
filtering/ranking, redaction or access rules:

1. Review the actual tool signatures and behavior against SKILL.md, the MCP
   catalog and workflows. Add or revise acceptance scenarios where needed.
2. Run `python scripts/check_workmind_skill.py`. The guard parses Python
   signatures without importing the application, compares documented names,
   parameter names, requiredness and literal defaults, and compares Git blob
   fingerprints (LF-normalized) of the watched files and complete skill bundle.
3. After the review, explicitly record its rationale:
   `python scripts/check_workmind_skill.py --refresh --reason "Describe review and changes"`.
   A behavior-preserving code change may keep the skill text unchanged, but
   still needs a review reason. Never regenerate the lock blindly.
4. Run `python scripts/check_workmind_skill.py` and
   `python -m unittest discover -s tests -p test_workmind_skill_contract.py`.
   Commit implementation, applicable skill updates and lock together.
5. On rollout, distribute the skill from the corresponding code revision.
   Re-run relevant behavioral acceptance scenarios on the chosen MCP client.

The guard intentionally covers complete Python source files in MCP/search/
knowledge and related config, model, session, storage, embedding, redaction
and dependency metadata. It may require review after an internal refactor.
When adding a dependency outside the watched scope that can change the
agent-facing contract, extend the watched paths and tests. The guard checks
freshness and literal signatures, not semantic correctness; human/agent
review and live acceptance tests are still required.

## Installation/update

Export only the canonical skill from the exact reviewed code commit:
```powershell
git archive --format=zip --output=workmind-skill.zip <reviewed-commit> skills/workmind-retrieval
```

Extract the archive into a temporary directory, copy its
`skills/workmind-retrieval` directory to the client skills directory.
For Harness use `$env:DSH_HOME\skills` or `$HOME\.dsh\skills`.
Back up any existing installed copy outside the client skills directory,
replace it with the reviewed bundle, and restart/reload the client.
Do not install multiple competing copies. Do not fetch a newer code branch
or modify a running WorkMind installation merely to update instructions.

For CI, the independent WorkMind skill contract workflow runs the guard
and its regression tests without installing WorkMind or connecting to any
database. Mark the status check required in the target branch protection/
ruleset if merges must be blocked by it. A green check does not imply live
model acceptance.

## OpenSpec

OpenSpec is configured in the repository. Any material agent-facing behavior
change must include the skill contract review and its acceptance in the same
OpenSpec change, as required by `openspec/specs/change-governance/spec.md`.
Follow [the OpenSpec workflow](openspec-workflow.md). Retain the independent
executable guard; OpenSpec structural validation does not replace it.
