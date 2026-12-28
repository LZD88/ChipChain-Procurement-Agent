import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from agent.chat_runs import ChatRunConflict, ChatRunRepository, ChatRunThreadNotFound
from agent.mysql_storage import CompatibleAIOMySQLSaver, MySQLStorage
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
async def test_concurrent_new_transcripts_and_replacement_do_not_lose_messages(prompt_db):
    ids = [str(uuid4()) for _ in range(32)]

    async def save(thread):
        await prompt_db.save_display_messages(thread, [{"content": thread}, {"content": "ack"}])

    await asyncio.gather(*(save(thread) for thread in ids))
    for thread in ids:
        assert await prompt_db.get_display_messages(thread) == [{"content": thread}, {"content": "ack"}]
    await prompt_db.save_display_messages(ids[0], [{"content": "changed"}])
    assert await prompt_db.get_display_messages(ids[0]) == [{"content": "changed"}]
    await prompt_db.save_display_messages(ids[0], [])
    assert not await prompt_db.get_display_messages(ids[0])


@pytest.mark.asyncio
async def test_concurrent_retries_create_only_one_run(prompt_db):
    repo = ChatRunRepository(prompt_db)
    request_id = uuid4()
    payload = {"message": "查询库存", "project_id": None}

    claims = await asyncio.gather(
        *(repo.claim("alice", request_id, "chat", payload, lease_token=uuid4()) for _ in range(6))
    )

    new_runs = [run for run, created in claims if created]
    assert len(new_runs) == 1
    (run,) = new_runs
    assert run.request_id == request_id
    assert run.kind == "chat"
    assert run.thread_id is None
    assert run.status == "claimed"
    assert all(previous == run for previous, _ in claims)
    assert await repo.get("alice", request_id) == run


@pytest.mark.asyncio
async def test_terminal_retention_deletes_only_old_finished_runs(prompt_db):
    await prompt_db.register_thread("retention-thread", "alice")
    repository = ChatRunRepository(prompt_db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old_id, recent_id, active_id = uuid4(), uuid4(), uuid4()
    old_token, recent_token, active_token = uuid4(), uuid4(), uuid4()
    payload = {"message": "retention"}
    for request_id, token in ((old_id, old_token), (recent_id, recent_token), (active_id, active_token)):
        await repository.claim("alice", request_id, "chat", payload, lease_token=token, thread_id="retention-thread")
        await repository.start("alice", request_id, "retention-thread", lease_token=token)
    assert await repository.finish("alice", old_id, "success", lease_token=old_token)
    assert await repository.finish("alice", recent_id, "failure", lease_token=recent_token)
    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE chat_runs SET updated_at=%s WHERE request_id=%s", (now - timedelta(days=31), str(old_id)))
        await cur.execute("UPDATE chat_runs SET updated_at=%s WHERE request_id=%s", (now - timedelta(days=2), str(recent_id)))
    assert await repository.purge_terminal(now=now, retention_days=30) == 1
    async with prompt_db.cursor() as cur:
        await cur.execute("SELECT request_id,status FROM chat_runs ORDER BY request_id")
        remaining = {row["request_id"]: row["status"] for row in await cur.fetchall()}
    assert remaining[str(recent_id)] == "failure"
    assert remaining[str(active_id)] in {"claimed", "running"}


@pytest.mark.asyncio
async def test_request_id_reuses_matching_json_and_rejects_changed_intent(prompt_db):
    repo = ChatRunRepository(prompt_db)
    await prompt_db.register_thread("thread-a", "alice")
    await prompt_db.register_thread("thread-b", "alice")
    request_id = uuid4()
    payload = {"decision": {"type": "approve", "quantity": 2}, "note": "确认"}

    run, created = await repo.claim("alice", request_id, "resume", payload, thread_id="thread-a", lease_token=uuid4())
    assert created
    reordered = {"note": "确认", "decision": {"quantity": 2, "type": "approve"}}
    assert await repo.claim(
        "alice", request_id, "resume", reordered, thread_id="thread-a", lease_token=uuid4(),
    ) == (run, False)

    with pytest.raises(ChatRunConflict):
        await repo.claim(
            "alice", request_id, "resume", {**payload, "note": "请修改"}, thread_id="thread-a", lease_token=uuid4(),
        )
    with pytest.raises(ChatRunConflict):
        await repo.claim("alice", request_id, "chat", payload, thread_id="thread-a", lease_token=uuid4())
    with pytest.raises(ChatRunConflict):
        await repo.claim("alice", request_id, "resume", payload, thread_id="thread-b", lease_token=uuid4())
    assert await repo.get("alice", request_id) == run


@pytest.mark.asyncio
async def test_chat_runs_and_thread_claims_are_scoped_to_account(prompt_db):
    repo = ChatRunRepository(prompt_db)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute(
            "INSERT INTO app_users (username, password_hash, created_at) "
            "VALUES (%s, %s, UTC_TIMESTAMP(6))",
            ("bob", "test"),
        )
    await prompt_db.register_thread("alice-thread", "alice")
    await prompt_db.register_thread("bob-thread", "bob")
    request_id = uuid4()
    payload = {"message": "查询库存"}

    alice_run, _ = await repo.claim(
        "alice", request_id, "chat", payload, thread_id="alice-thread", lease_token=uuid4(),
    )
    assert await repo.get("bob", request_id) is None
    for thread_id in ("alice-thread", "absent-thread"):
        with pytest.raises(ChatRunThreadNotFound):
            await repo.claim("bob", request_id, "chat", payload, thread_id=thread_id, lease_token=uuid4())
        assert await repo.get("bob", request_id) is None

    bob_run, created = await repo.claim(
        "bob", request_id, "chat", payload, thread_id="bob-thread", lease_token=uuid4(),
    )
    assert created
    assert alice_run.thread_id == "alice-thread"
    assert bob_run.thread_id == "bob-thread"
    assert await repo.get("alice", request_id) == alice_run
    assert await repo.get("bob", request_id) == bob_run


@pytest.mark.asyncio
async def test_retry_reuses_original_request_after_thread_deletion(prompt_db):
    repo = ChatRunRepository(prompt_db)
    thread_id = "deleted-thread"
    await prompt_db.register_thread(thread_id, "alice")
    request_id = uuid4()
    payload = {"decisions": [{"type": "approve"}]}
    original, created = await repo.claim(
        "alice", request_id, "resume", payload, thread_id=thread_id, lease_token=uuid4(),
    )
    assert created

    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("DELETE FROM chat_threads WHERE thread_id = %s", (thread_id,))

    recovered, created = await repo.claim(
        "alice", request_id, "resume", payload, thread_id=thread_id, lease_token=uuid4(),
    )
    assert not created
    assert recovered.request_id == original.request_id
    assert recovered.status == original.status
    assert recovered.thread_id is None
    assert recovered == await repo.get("alice", request_id)

    new_request_id = uuid4()
    with pytest.raises(ChatRunThreadNotFound):
        await repo.claim("alice", new_request_id, "resume", payload, thread_id=thread_id, lease_token=uuid4())
    assert await repo.get("alice", new_request_id) is None


@pytest.mark.asyncio
async def test_competing_claims_only_allow_the_winner_to_execute_and_save(prompt_db):
    thread_id = "lease-claim-thread"
    await prompt_db.register_thread(thread_id, "alice")
    request_id = uuid4()
    payload = {"message": "查询库存"}
    repos = [ChatRunRepository(prompt_db), ChatRunRepository(prompt_db)]
    tokens = [uuid4(), uuid4()]

    claims = await asyncio.gather(*(
        repo.claim("alice", request_id, "chat", payload, thread_id=thread_id, lease_token=token)
        for repo, token in zip(repos, tokens, strict=True)
    ))
    assert sum(created for _, created in claims) == 1
    starts = await asyncio.gather(*(
        repo.start("alice", request_id, thread_id, lease_token=token)
        for repo, token in zip(repos, tokens, strict=True)
    ))
    assert starts == [created for _, created in claims]

    winner = starts.index(True)
    loser = 1 - winner
    assert await repos[winner].renew_lease("alice", request_id, lease_token=tokens[winner])
    assert not await repos[loser].renew_lease("alice", request_id, lease_token=tokens[loser])
    assert not await repos[loser].finish("alice", request_id, "failure", lease_token=tokens[loser])
    assert (await repos[winner].get("alice", request_id)).status == "running"
    assert await repos[winner].finish("alice", request_id, "success", lease_token=tokens[winner])
    assert not await repos[winner].finish("alice", request_id, "failure", lease_token=tokens[winner])
    assert (await repos[loser].get("alice", request_id)).status == "success"


@pytest.mark.asyncio
async def test_expired_lease_cannot_start_or_renew_and_replaced_owner_cannot_finish(prompt_db):
    repo = ChatRunRepository(prompt_db)
    thread_id = "lease-expired-thread"
    await prompt_db.register_thread(thread_id, "alice")
    request_id, old_token, new_token = uuid4(), uuid4(), uuid4()
    await repo.claim("alice", request_id, "chat", {"message": "查询库存"}, lease_token=old_token)

    async with prompt_db.cursor() as cur:
        await cur.execute(
            "UPDATE chat_runs SET lease_expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND "
            "WHERE user_id = %s AND request_id = %s", ("alice", str(request_id)),
        )
    assert not await repo.start("alice", request_id, thread_id, lease_token=old_token)
    assert not await repo.renew_lease("alice", request_id, lease_token=old_token)

    # Model a later worker reclaiming a run without executing the previous worker's request.
    async with prompt_db.cursor() as cur:
        await cur.execute(
            "UPDATE chat_runs SET lease_token = %s, lease_expires_at = UTC_TIMESTAMP(6) + INTERVAL 1 MINUTE "
            "WHERE user_id = %s AND request_id = %s", (str(new_token), "alice", str(request_id)),
        )
    assert await repo.start("alice", request_id, thread_id, lease_token=new_token)
    assert not await repo.finish("alice", request_id, "cancelled", lease_token=old_token)
    assert await repo.finish("alice", request_id, "success", lease_token=new_token)


@pytest.mark.asyncio
async def test_concurrent_startup_upgrades_legacy_chat_runs_and_preserves_results(prompt_db):
    thread_id = "lease-legacy-thread"
    await prompt_db.register_thread(thread_id, "alice")
    request_id, token = uuid4(), uuid4()
    payload = {"message": "查询库存"}
    repo = ChatRunRepository(prompt_db)
    await repo.claim("alice", request_id, "chat", payload, thread_id=thread_id, lease_token=token)
    assert await repo.start("alice", request_id, thread_id, lease_token=token)
    assert await repo.finish("alice", request_id, "success", lease_token=token)
    previous = await repo.get("alice", request_id)

    await CompatibleAIOMySQLSaver(prompt_db.pool).setup()
    async with prompt_db.cursor() as cur:
        await cur.execute("SELECT DATABASE() AS name")
        database = (await cur.fetchone())["name"]
        await cur.execute(
            "ALTER TABLE chat_runs DROP COLUMN execution_phase, "
            "DROP COLUMN lease_token, DROP COLUMN lease_expires_at"
        )

    settings = replace(prompt_db.settings, database=database, auto_create_database=False)
    instances = [MySQLStorage(settings), MySQLStorage(settings)]
    try:
        async with asyncio.TaskGroup() as tasks:
            for instance in instances:
                tasks.create_task(instance.initialize())
        upgraded = ChatRunRepository(instances[1])
        row = await upgraded.get("alice", request_id)
        assert (row.status, row.thread_id, row.created_at, row.updated_at) == (
            previous.status, previous.thread_id, previous.created_at, previous.updated_at,
        )
        assert await upgraded.claim(
            "alice", request_id, "chat", payload, thread_id=thread_id, lease_token=uuid4(),
        ) == (row, False)
        assert not await upgraded.start("alice", request_id, thread_id, lease_token=token)

        new_id, new_token = uuid4(), uuid4()
        assert (await upgraded.claim("alice", new_id, "chat", payload, lease_token=new_token))[1]
        assert await upgraded.start("alice", new_id, thread_id, lease_token=new_token)
    finally:
        await asyncio.gather(*(instance.close() for instance in instances))
