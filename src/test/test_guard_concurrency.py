"""Exercise actual NeMo input checks with only the provider transport isolated."""
import asyncio
import json
import shutil

import httpx
import pytest
from langchain_openai import ChatOpenAI

from agent.input_guard import DEFAULT_GUARDRAILS_DIR, InputGuard, InputSafetyError
from agent.prompt_releases.usage import CURRENT_USAGE, UsageRecorder


@pytest.mark.asyncio
async def test_guard_reuse_preserves_user_metering_and_live_rule_changes(tmp_path):
    directory = tmp_path / "guard"
    shutil.copytree(DEFAULT_GUARDRAILS_DIR, directory)
    calls = []

    async def provider(request):
        messages = json.loads(request.content)["messages"]
        calls.append((messages[-1]["content"].strip(), messages[0]["content"]))
        await asyncio.sleep(.01)
        return httpx.Response(200, json={
            "id": "check", "object": "chat.completion", "created": 0, "model": "guard",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ALLOW"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 1, "total_tokens": 12},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        model = ChatOpenAI(api_key="test-only", model="guard", max_retries=0, http_async_client=client,
                           base_url="http://127.0.0.1:1/v1")
        guard = InputGuard(model=model, config_path=directory)

        async def check(n):
            recorder = UsageRecorder()
            token = CURRENT_USAGE.set(recorder)
            try:
                assert await guard.check_text(f"check-{n}", user_id=f"operator-{n}") is None
                assert len(recorder.calls) == 1
            finally:
                CURRENT_USAGE.reset(token)

        await asyncio.gather(*(check(n) for n in range(10)))
        assert len(calls) == 10
        for text, system in calls:
            assert json.dumps("operator-" + text.split("-")[1]) in system
        rules = directory / "policies.yml"
        rules.write_text(rules.read_text(encoding="utf8").replace("16000", "2"), encoding="utf8")
        with pytest.raises(InputSafetyError):
            await guard.check_text("check-10", user_id="operator-10")
        assert len(calls) == 10
