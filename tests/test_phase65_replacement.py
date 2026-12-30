"""Regression for Sarathi #25 and NCP #94. Run against disposable stores only."""
import pytest
from test_protected_execution import _LiveNCPFixture, _Joint, _FakeTarget
from src.protected_execution import ProtectedTaskState

@pytest.mark.parametrize('backend',['sqlite','pgvector'])
def test_approval_expires_when_a_new_contract_reuses_the_same_revision(tmp_path, caplog, backend):
    fx = _LiveNCPFixture(tmp_path, backend=backend)
    try:
        j = _Joint(fx, tmp_path, caplog)
        policy = j.policy()
        approval = j.approved(policy).to_dict()
        assert j.worker().evaluate_on_resume(
            policy, ProtectedTaskState.from_dict(approval), j.TASK
        ).allowed
        j.set_partitions(500)
        held = fx.read_guard().validate(j.TASK)
        assert held.requires_revalidation
        fx.seed_evidence('review', 500, written_by='reviewer',
                         source_refs=[fx.revision_token('ev_250')], condition_key='review_note')
        cons = fx._open(fx.agent_scope)
        renewed = cons.revalidate(j.contract.contract_id, held.revision, ['review'])
        assert renewed.valid
        cons.retire(j.contract.contract_id, renewed.contract_revision, 'replaced')
        replacement = fx.register_contract(j.TASK, 'ev_250')
        assert replacement.contract_id != j.contract.contract_id
        # The old worker did not observe the changes between approval and restart.
        verdict = j.worker().evaluate_on_resume(
            policy, ProtectedTaskState.from_dict(approval), j.TASK
        )
        target = _FakeTarget()
        out = j.write(j.worker(), policy, ProtectedTaskState.from_dict(approval),
                      target, 'pre-change-plan', value=250)
        assert (verdict.allowed, out.committed, len(target.effects)) == (False, False, 0)
    finally:
        fx.close()
