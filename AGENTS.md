# WorkMind — developer and automation-agent instructions

## Protect live user data

- The Git repository contains code and documentation, **not** the user's PostgreSQL, CAS, Qdrant or backups.
- Never delete, truncate, reset or reinitialize a live WorkMind database, CAS object store, Qdrant persistent volumes, history cursors or checkpoints as an incidental step in development.
- Never execute `docker compose down -v`, `docker volume prune` or `docker system prune --volumes` as a cleanup shortcut.
- Before any potentially destructive operation, identify which processes, scheduled tasks, junctions/symlinks and physical volumes are involved; require explicit consent for the exact targets.
- Never add real email addresses, mailbox stores, secrets, backup files, user-specific paths or corporate content to Git.

## Historical import and completion

- Follow [historical import upgrade](docs/operations/history-mail-first-upgrade.md) for mail-first changes and safe resumption.
- **Completion of mail import is not completion of attachment processing.** Inspect both import cursors and both processing queues, and account for unsupported/empty/corrupt/truncated attachments.
- Reindexing previously indexed attachments is an explicit opt-in operation, never an automatic side effect of a code update.
- While a history or attachment process is running, do not hot-replace imported Python modules or modify its runner script in the deployed checkout.

## Mandatory post-import cleanup follow-up

- Active tracking task: [issue #7](https://github.com/myownacc027-hash/WorkMind/issues/7).
- Authoritative operational checklist: [post-import-cleanup.md](docs/operations/post-import-cleanup.md).
- Routine production backup rotation is tracked in [BACKUP-02 issue #8](https://github.com/myownacc027-hash/WorkMind/issues/8), independently from one-time post-import cleanup in issue #7. The target is two most recent verified backups plus one distinct monthly backup, not the obsolete 7/4/6 archive proposal. BACKUP-02 is NOT YET implemented: never infer that old backups may be deleted automatically.
- Keep issue #7 **open** until: mail and attachments finish, indexes/CAS are verified, a new post-import backup is verified (preferably restore-tested), the owner approves an inventory of cleanup targets, the cleanup is executed, and WorkMind passes post-cleanup checks.
- The only default cleanup behavior is **read-only inventory/dry-run**; deletion requires explicit approval for each affected category/path. Do not delete the last verified recovery point.

## Mandatory retrieval skill contract review

- The canonical agent skill is [skills/workmind-retrieval](skills/workmind-retrieval/SKILL.md). Its MCP catalog and evidence workflows are part of the public interface, not optional documentation.
- Any change to MCP registration, tool arguments/defaults, source identity, search/filter/ranking, provenance, redaction, knowledge access or storage contracts requires reviewing the whole retrieval skill in the same change. Update affected instructions and acceptance scenarios, or record why they remain correct.
- Before declaring the change complete, run `python scripts/check_workmind_skill.py` and `python -m unittest discover -s tests -p test_workmind_skill_contract.py`. A stale lock is a review failure, not permission to bypass the check. Refresh only after semantic review with `python scripts/check_workmind_skill.py --refresh --reason "..."`. Never auto-refresh in CI. Commit the lock and affected skill files with the implementation.
- Keep the skill client-neutral and free of private data, machine-specific paths, credentials and hardcoded live counts. Deploy a copy corresponding to the installed MCP version, not an arbitrary latest branch. See [skill maintenance](docs/operations/skill-maintenance.md).

## Mandatory OpenSpec workflow

- Use [OpenSpec](docs/operations/openspec-workflow.md) for material changes to behavior, public MCP/API contracts, architecture, persistence, security or data processing. Read the affected `openspec/specs/` and active changes before coding; avoid overlapping changes.
- Draft `proposal.md`, delta specs, `design.md`, and `tasks.md` in one named change. Agree material requirements, risks and acceptance criteria with the owner before implementation. Preserve existing behavior and scope. Pure small edits with no behavioral/risk change need no separate change; substantial no-spec refactors/tooling must document `skip_specs: true` and why.
- Treat the canonical retrieval Skill as an agent-facing contract. Include its review, applicable updates, guard refresh with rationale, and behavioral acceptance in the same relevant change; the independent skill contract check remains mandatory.
- Validate using the CLI version pinned in `openspec/cli-version.txt`: `openspec validate --all --strict --no-interactive` and `openspec validate --archived --no-interactive`. Complete the relevant automated and acceptance tests. Do not mark unverified tasks done; archive only after agreed acceptance and verify merged specs. Distinguish implemented code from deployed and live-tested behavior.
- OpenSpec is development tooling, not permission to change the live database, Docker volumes, scheduled tasks or backups. Use isolated development/test environments and separate authorized deployment.

This file is deliberately short. The linked runbooks contain the operational details and are versioned with the project.
