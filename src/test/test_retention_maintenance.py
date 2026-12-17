from unittest.mock import AsyncMock

import pytest
from test_prompt_repository_mysql import prompt_db

from agent.retention import RetentionMaintenance, RetentionSettings


def settings(**changes):
    values = dict(interval_seconds=60, batch_size=2, max_batches=3, decision_days=90, chat_run_days=30)
    values.update(changes)
    return RetentionSettings(**values)


@pytest.mark.asyncio
async def test_once_drains_batches_and_keeps_failures_isolated(prompt_db):
    decisions = AsyncMock()
    decisions.purge_expired.side_effect = [["d1", "d2"], ["d3"]]
    chat_runs = AsyncMock()
    chat_runs.purge_terminal.side_effect = RuntimeError("database unavailable")
    maintenance = RetentionMaintenance(prompt_db, settings=settings(), decisions=decisions, chat_runs=chat_runs)

    assert await maintenance.run_once() == {"decisions": 3, "chat_runs": 0, "online_drafts": 0}
    assert decisions.purge_expired.await_count == 2
    chat_runs.purge_terminal.assert_awaited_once_with(retention_days=30, limit=2)


@pytest.mark.asyncio
async def test_decision_failure_does_not_stop_chat_request_cleanup(prompt_db):
    decisions = AsyncMock()
    decisions.purge_expired.side_effect = RuntimeError("database unavailable")
    chat_runs = AsyncMock()
    chat_runs.purge_terminal.return_value = 1
    maintenance = RetentionMaintenance(prompt_db, settings=settings(), decisions=decisions, chat_runs=chat_runs)

    assert await maintenance.run_once() == {"decisions": 0, "chat_runs": 1, "online_drafts": 0}


def test_invalid_environment_is_rejected(monkeypatch):
    monkeypatch.setenv("CHAT_RUN_RETENTION_DAYS", "0")
    with pytest.raises(ValueError, match="CHAT_RUN_RETENTION_DAYS"):
        RetentionSettings.from_env()
