import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from agent.decision_repository import DecisionRepository
from api_view import chat_erp_recovery
from mcp_server.tools.order_tools import AuthorizedOrderClaim, dispatch_claimed_order
from test_decision_repository import make_evidence
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
@pytest.mark.parametrize("erp_status", ["COMPLETED", "ABSENT"])
async def test_restart_reconciles_the_original_dispatch_without_reposting(prompt_db, monkeypatch, erp_status):
    repository = DecisionRepository(prompt_db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    evidence = replace(make_evidence(), created_at=now, expires_at=now + timedelta(minutes=5))
    await prompt_db.register_thread(evidence.thread_id, "alice")
    await repository.insert(evidence)
    claim_token = "c" * 64
    idem_key = "agent-order:" + "e" * 64
    diagnostic_id = str(uuid4())
    order_number = "POA20260101RECONCILE1"
    await repository.claim(evidence.decision_id, "alice", claim_token=claim_token, idempotency_key=idem_key)

    class LostConnection:
        async def post(self, path, **kwargs):
            assert path == "/orders/create"
            assert kwargs["headers"]["Idempotency-Key"] == idem_key
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await dispatch_claimed_order(
            repository, LostConnection(), owner_user_id="alice", decision_id=evidence.decision_id,
            authorization=AuthorizedOrderClaim(claim_token, idem_key, {}),
            request_data={"orderNumber": order_number}, trace_id=diagnostic_id,
        )

    lookups = []

    def lookup(request):
        lookups.append(request.url.path)
        assert request.method == "GET"
        data = {"status": erp_status}
        if erp_status == "COMPLETED":
            data["order"] = {"id": 501, "orderNumber": order_number}
        return httpx.Response(200, json={"code": 200, "data": data})

    monkeypatch.setattr(chat_erp_recovery, "_open_erp_client", lambda: httpx.AsyncClient(
        base_url="http://test/api", transport=httpx.MockTransport(lookup),
    ))
    recover = chat_erp_recovery.recover_erp_outcome
    assert await recover(prompt_db, user_id="bob", thread_id=evidence.thread_id, diagnostic_id=diagnostic_id) is None
    assert await recover(prompt_db, user_id="alice", thread_id="other-thread", diagnostic_id=diagnostic_id) is None
    assert await recover(prompt_db, user_id="alice", thread_id=evidence.thread_id, diagnostic_id=str(uuid4())) is None
    assert not lookups

    result = await recover(prompt_db, user_id="alice", thread_id=evidence.thread_id, diagnostic_id=diagnostic_id)
    claim = await repository.get_claim(evidence.decision_id, "alice")
    assert lookups == [f"/api/orders/idempotency/{idem_key}"]
    assert result.decision_id == evidence.decision_id and result.order_number == order_number
    if erp_status == "COMPLETED":
        assert result.status == "success" and result.order_id == 501
        assert claim["claim_state"] == "SUCCEEDED"
        assert await recover(
            prompt_db, user_id="alice", thread_id=evidence.thread_id, diagnostic_id=diagnostic_id,
        ) == result
        assert len(lookups) == 1
    else:
        assert result.status == "needs_review" and result.order_id is None
        assert claim["claim_state"] == "RECONCILIATION_REQUIRED"
