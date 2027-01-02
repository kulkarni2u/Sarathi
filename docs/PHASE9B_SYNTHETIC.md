# Phase 9B local experiment

The baseline is Sarathi 8504ff970d141ddabd6105d57d554604c836362f. Both CI references are pinned to NCP 2dfbeb238307ab5757e994355f5f06966f3d25ac, which adds `authority_lost` on top of merged PR #102 (fca9177e913d6578a3165a8d94eb9c8657090305).

## Boundaries and gaps

- LearningStore in src/runtime/learning.py aggregates signals. The existing improvement tracker in src/ncp_adapter/improvement.py reports outcomes. Neither issues policy permissions.
- The registered-workspace subprocess in src/service/full_engine.py resolves a task reservation and protected task approval. No task approval, learning feedback, legacy proposal acceptance or prompt feeds this experiment.
- src/ncp_adapter/intelligence_v1.py reserves proposal and decision. Only this isolated reader opts in. src/policy/replay.py uses compiler.py and validator.py on fresh policy packs with one fixed staging rule. The evaluator has no dispatch interface. No deployment or provider adapter is connected.
- NCP owns independent incident counting and draft creation. The experiment starts at the resulting proposal. It cannot prove provenance, retry counting, or mirror suppression upstream. The 36 receiver records target NCP's receiver and remain 9A tests.

## Run locally

From a checkout with project dependencies and pytest and jsonschema installed, run

    PYTHONPATH=src python -m pytest -q -rs tests/test_runtime_learning.py tests/test_ncp_adapter/test_improvement.py tests/test_phase9b.py --junitxml=phase9b-junit.xml

The five JSON inputs under tests/fixtures/phase9b/v3 are verbatim V3 fixtures from merged neural-context-protocol PR #102 at fca9177e913d6578a3165a8d94eb9c8657090305. Add that checkout to PYTHONPATH before src to exercise the two direct SQLite tests. They skip if ncp.policy is absent. inputs.json adds local synthetic replay cases, and holdout.json the separate evaluation set. Tests freeze the clock in the draft window.

The digest is SHA-256 of ASCII compact sorted JSON for ["ncp-policy-proposal/1", covered_payload]. Only known fields count, recursively. Review shows the original envelope next to digest_covered_payload. F06 v1 yields ac54b00d42c51a7344da4069bf71fc5d313aef1cd5bee2eb675b7a89d787e0d1. Both V3 vectors must match byte for byte. Replay IDs include ordered inputs, the holdout, scope, base and this digest. Latencies measure only local evaluation. Bytes approximate input volume. There is no provider savings estimate.

## Incidents and holdout

`replay(key, session, cases, holdout)` takes two frozen sets. The failures in `cases` must be exactly the incidents that led to the rule. `holdout` has cases that had no part in it: its IDs are disjoint from the incidents and from `cases`, it has both errors and valid inputs, and it skips none. It cannot stand in for an incident. The report shows its figures apart, as `holdout_base` and `holdout_candidate`. An approval is refused unless both sets pass, and it is for both, because the replay ID covers them. `simulate` runs the cases of either set in the pilot, in control and after a rollback.

The evaluator knows six inputs (three kinds of change, with or without evidence). A holdout shows that the rule is not tied to the incident IDs. It does not show that the rule helps with new kinds of work. A documentation change is outside the rule, so it does not test an exception that overrides a matching rule.

## Who may decide

NCP's `[principals]` is the one place that says who may decide. The `Grant` here can refuse more and never allow what NCP does not.

- Before workers switch, and again after, `activate` asks NCP for the proposal. NCP takes back an unused approval as soon as it sees that the owner may not decide any more, and it does not come back with the owner. A new version is needed.
- If NCP cannot be asked, nothing is activated, nothing is decided under a running pilot, and `reconcile` raises and changes nothing.
- `reconcile` restores the workers if NCP says `authority_lost` for the running pilot, also if the directory here still knows the owner.
- After any automatic recovery of an activated pilot, one `observed` event with the base version and no actor goes to NCP. NCP then answers `frozen` (`not_reconciled`) to every reader until the owner has rolled back. The receipt with `actor="recovery"` stays local.
- An activation that is still waiting is sent first. If the owner has lost authority in NCP by then, NCP refuses it as `authority_lost` and keeps the refusal, and the row stays here as `delivered=-2`. The approval is gone with it, also if the owner is back before the next call. A rollback in the name of such an owner is refused too, and waits until they are back.

This needs an NCP that has `authority_lost`. An older one accepts what a revoked owner had approved. On pgvector it needs `ncp migrate` up to 027.

Evidence withdrawn only in the `Grant` freezes the pilot with the candidate still loaded. NCP is not told, because the base is not in force; it has its own view of the evidence.

## Operating model

Use one trusted disposable SQLite file per workspace/project/pipeline with a fixed simulated worker roster. The caller supplies a trusted session resolver. Grant must reflect current authenticated human policy ownership, decide_policy, authority revision, scoped cohort access, suspension and authorized evidence verification. Never construct it from the proposal, the task, or an untrusted request. The tests use an in-memory identity directory. No external identity service or evidence fetch runs here.

After ingest, replay and review, present the complete review result including review_due to the owner. Use decide with approve, reject or request_revision. A separate activate call is required. Only simulate can exercise the rule against frozen cases. Reconcile on startup and on authority changes with trusted current context. Withdrawn evidence freezes affected execution pending owner rollback. Other lost authority triggers restoration on reconciliation. In connected mode, an automatic recovery after an activation event restores workers to base, records a local-only `recovery_rollback` receipt with `actor="recovery"` (`delivered=-1`), and leaves the pilot `frozen`, and queues an `observed` event without an actor rather than an owner-attributed `rolled_back`; the owner must explicitly call `rollback` once authority is restored (or sync must handle an explicit activation refusal). Rollback and retirement are separate exits from active. Both verify every simulated worker. A newer draft cannot prevent restoring the prior version locally. V3 checks rollback against the running version even after an edit. An unconfirmed restore stays paused. The events table is an ordered outbox. Decisions use the authenticated owner. The separate Sarathi service requires report_policy to mirror policy_event. Recovery before activation is recorded locally only. Use sync with separate NCP owner and reporter PolicySessions. The pilot keeps only the reporter session. The adapter translates accepted and duplicate receipts to local acknowledgements. An explicit activation refusal verifies base worker state (using persisted event history when a local rollback or recovery already ran), preserves the original refused activation (`delivered=-2`) and any local rollback/recovery receipt (`delivered=-1`), and sends one observed event with the next sync, the one that a recovery has queued already if there is one. Ambiguous worker state never clears a freeze or queues observed. An ambiguous receipt stays pending so the original record ID is retried first. Other refused rows block the queue pending operator review.

In connected mode, sync the owner approval before activate and the activation before simulation. The adapter checks proposal eligibility, content, approval and execution state before switching. Each governed simulation requires matching execution state. Failures or freezes deny execution. Local-only simulation uses a separate database binding.

A production integration still needs merged 9A, real session and evidence adapters, review scheduling, pgvector/Redis validation, and separate authorization. No external review has been scheduled. SQLite rows simulate workers. The file is trusted local state and provides no protection against a malicious database writer.
