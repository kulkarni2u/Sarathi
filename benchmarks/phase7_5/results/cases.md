# Frozen cases (h: held out, c: calibration)

| Case | Commit | Lines | Title |
|---|---|---|---|
| h01 | 13c712fe54 | 13 | refactor(async-tools): make the loop's model a required argument |
| h02 | 2b6fc927fa | 20 | feat: cut harness and subagent token overhead (v1.9.6) |
| h03 | a9b343d493 | 123 | fix: notice holds and contracts recorded while a stream check reads |
| h04 | cd4e6fc9a7 | 104 | Let clients follow the changes to their own tasks |
| h05 | 212d9b475a | 16 | feat(budget): adaptive budget can protect unproven slots (v1.9.7 R7) |
| h06 | 301ae964c6 | 111 | Add ensure_cached() convenience wrapper for DAG orchestrator harnesses |
| h07 | 6d918634c3 | 67 | Fix skill_cache to preserve content byte-for-byte |
| h08 | a0ac9d6e81 | 65 | fix(knowledge): a turn that saw two versions of a chunk has unknown sources |
| h09 | 4f564cb2a7 | 39 | fix: validate ontology backend at construction; keep stream sections consistent |
| h10 | efbcf537d6 | 12 | fix(anthropic): end the cached prompt prefix before per-turn whispers |
| h11 | 5c66de3327 | 174 | fix(integration): stop a stream before it delivers outdated text |
| h12 | 0331d5923a | 142 | fix(insights): address PR #86 Round 2 review findings (A-07, A-08, A-09) |
| h13 | 78b603e2e8 | 34 | fix: require explicit ttl for v2 whisper signatures; clean CLI ontology errors |
| h14 | 8bce2e67a1 | 94 | fix(mcp): hold ncp_post_turn memory_chunks to ncp_write_memory's checks |
| h15 | f1d2269fa3 | 92 | fix(integration): replace a memo and its sources as one row |
| h16 | c84f32dc13 | 93 | fix(decisions): make precedent reuse reachable, and prove it from any harness |
| h17 | a089d5ff10 | 38 | fix(ontology): consistent service counts and unresolved key collapse in scan report |
| h18 | fe1e8917fa | 43 | fix: enforce pipeline ownership in CAP-T2 grounded-claims evidence check |
| h19 | d748b18588 | 48 | fix: authenticate HTTP dogfood server and client |
| h20 | 592ef18344 | 61 | feat: turn on cheap embeddings by default (CAP-C4), with graceful fallback |
| h21 | 201a72015f | 8 | feat(api): carry the applied context policy identity on run/stream responses |
| h22 | eb23f01f3a | 14 | fix(context_policy): normalize edge_expansion_types; reject empty list |
| h23 | a0527a65e6 | 79 | feat(bench): add a plain BM25 RAG baseline and report where it ties or beats NCP |
| h24 | 4af5b5188b | 71 | fix(ontology): make scanner YAML parsing linear-time (CodeQL py/redos) |
| h25 | d63f5f13af | 79 | feat(decisions): typed filters on the ncp precedents CLI |
| h26 | 39eed98cab | 131 | Wire CAP-C3 memoization into ncp.api, claude-plugin, and agent-plugin |
| h27 | 07e5af61d2 | 84 | fix: record a seen change only against contracts as they were |
| h28 | c691b25604 | 22 | fix(integration): few queries however many marked chunks one author wrote |
| h29 | 9485e33918 | 7 | fix(overview): ring task creators when the overview expires a lease into failure |
| h30 | 3c186a796b | 51 | Report which agreement a task check is about: contract_set_id |
| c01 | 16ba59b5f0 | 19 | Revert "fix(integration): concurrent reads no longer look like a rolled-back sidecar" |
| c02 | fe8cdbdbf3 | 37 | fix(ontology): scope JMS creator rule to the send's own args; count unresolved per site |
| c03 | 9ddc0d1e8f | 143 | fix: keep v1.9.6 token savings in v1.9.7 |
| c04 | 3e274c3f05 | 56 | Add ncp_verify_memo: fix ncp_lookup_memo never hitting under default config |
| c05 | a3e557d2df | 143 | fix(integration): nothing hidden shapes what a guarded snapshot shows |
| c06 | 9970402611 | 98 | Pair runs by task and hold the candidate to a latency limit |
| c07 | 9c6a125502 | 50 | fix(integration): a stricter snapshot request leaves no trace of what it excludes |
| c08 | b3a78f72fa | 63 | fix(fanin): never merge opposite or time-disjoint claims; flag them first |
| c09 | 0229faa8f2 | 106 | feat(mcp): optional pipeline/model/provider scope on memo signatures |
| c10 | 44220778c0 | 62 | fix(decisions): reject scalars where the tool schema says array |
| c11 | a5ad73e219 | 39 | Fix ontology SQLite store review findings |
| c12 | 70eff8bd5b | 22 | fix(handoff): persist completions that repeat earlier output |
| c13 | 284160e32a | 54 | fix(task-watch): keep stores with the old peek_whispers signature working |
| c14 | d0231ad257 | 144 | fix: hold a changed source of a task also if the answer shows it |
| c15 | adff92c568 | 13 | feat(ontology): hash unresolved JS template-literal keys |
| c16 | 931068a83b | 14 | fix: hold what a stream check saw, not what a second reading finds |
| c17 | 6d42f646cf | 37 | fix(ontology): match JMS lambda/anonymous creators and SQS consumer-builder calls |
| c18 | a56bfb89d3 | 40 | Fix ontology MCP facade review findings |
| c19 | e918bcc1ea | 94 | fix(principals): close five bypasses found by adversarial review |
| c20 | e0bf81e59d | 109 | Explain an event by the contracts it is about, as they were then |
| c21 | b3180b1ad1 | 39 | Fix ontology retrieval review findings |
| c22 | 5498def347 | 47 | Fix graph-first ontology context review findings |
| c23 | 6caba47265 | 131 | feat(context_policy): select a context policy per request |
| c24 | 82e4fb600b | 35 | Fix ontology examples and docs review findings |
| c25 | fe8cdbdbf3 | 37 | fix(ontology): scope JMS creator rule to the send's own args; count unresolved per site |
| c26 | 9ddc0d1e8f | 143 | fix: keep v1.9.6 token savings in v1.9.7 |
| c27 | 3e274c3f05 | 56 | Add ncp_verify_memo: fix ncp_lookup_memo never hitting under default config |
| c28 | a3e557d2df | 143 | fix(integration): nothing hidden shapes what a guarded snapshot shows |
| c29 | 9970402611 | 98 | Pair runs by task and hold the candidate to a latency limit |
| c30 | 9c6a125502 | 50 | fix(integration): a stricter snapshot request leaves no trace of what it excludes |
| c31 | b3a78f72fa | 63 | fix(fanin): never merge opposite or time-disjoint claims; flag them first |
| c32 | 0229faa8f2 | 106 | feat(mcp): optional pipeline/model/provider scope on memo signatures |
| c33 | 44220778c0 | 62 | fix(decisions): reject scalars where the tool schema says array |
| c34 | 70eff8bd5b | 22 | fix(handoff): persist completions that repeat earlier output |
| c35 | 284160e32a | 54 | fix(task-watch): keep stores with the old peek_whispers signature working |
| c36 | d0231ad257 | 144 | fix: hold a changed source of a task also if the answer shows it |
| c37 | adff92c568 | 13 | feat(ontology): hash unresolved JS template-literal keys |
| c38 | 931068a83b | 14 | fix: hold what a stream check saw, not what a second reading finds |
| c39 | 6d42f646cf | 37 | fix(ontology): match JMS lambda/anonymous creators and SQS consumer-builder calls |
| c40 | a56bfb89d3 | 40 | Fix ontology MCP facade review findings |
| c41 | e918bcc1ea | 94 | fix(principals): close five bypasses found by adversarial review |
| c42 | e0bf81e59d | 109 | Explain an event by the contracts it is about, as they were then |
| c43 | b3180b1ad1 | 39 | Fix ontology retrieval review findings |
| c44 | 5498def347 | 47 | Fix graph-first ontology context review findings |
| c45 | 6caba47265 | 131 | feat(context_policy): select a context policy per request |
| c46 | 82e4fb600b | 35 | Fix ontology examples and docs review findings |
