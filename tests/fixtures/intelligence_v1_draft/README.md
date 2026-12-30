# Draft `intelligence_v1` fixtures (Phase 7B)

These synthetic fixtures are **local draft placeholders** authored by Antigravity for
Phase 7B development before NCP PR 7A publishes the canonical schemas and fixtures under
`neural-context-protocol/tests/fixtures/intelligence_v1/`.

Once PR 7A merges:
1. Move both CI pins in `.github/workflows/ci.yml` (fixture checkout and
   `neural-context-protocol` package install) to the merged 7A commit SHA.
2. Point `SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR` at `.ncp-fixtures/tests/fixtures/intelligence_v1`.
3. Reconcile any field differences identified during 7A schema review and remove or archive
   any superseded draft files.

## Files
- `f01_baseline.json` — Run `r1`, task `t1`, retrieval `q1` (required `p1`, optional `f1`),
  read both, verify only `f1`, duplicate outcome leaves 1 attempt and 1 usage charge.
- `f02_missing_input.json` — Step B declares 250 partitions with only `size_rev`; step C
  depends on B; live values `500`, `250`, or `unknown` wait for review; complete 250 record
  with live `500` reruns affected pure steps.
- `f03_replacement.json` — Contract approved at revision 1, replaced by another at revision 1
  (`contract_set_id` changes); old plan rejected on resume and before writing; fresh approval
  + lost ack + same-key retry produces one effect.
- `edge_cases.json` — Additive optional fields, unknown major version (`schema_version: 2`),
  conflicting duplicate `record_id`, missing usage (`mode: "unavailable"`), older NCP response
  without `retrieval.v1` envelope, and scope conflict.
