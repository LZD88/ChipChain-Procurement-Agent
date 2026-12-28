"""Validate failure accounting at the HTTP boundary without launching a benchmark."""
import json
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from benchmark_chat import distribution, quote


def test_nearest_rank_uses_only_measured_values():
    assert distribution([]) == {"p50": None, "p95": None, "p99": None}
    assert distribution(i / 1000 for i in range(1, 101)) == {"p50": 50, "p95": 95, "p99": 99}


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [[], [{"type": "error"}], [{"type": "done", "partial": True}],
                                  [{"type": "done", "interrupted": True}]])
async def test_http_200_without_completed_quote_is_not_success(tail):
    def respond(request):
        frames = [{"type": "session", "thread_id": "t"}, {"type": "token", "content": "DEC-1"},
                  {"type": "usage"}, *tail]
        return httpx.Response(200, text="".join(f"data: {json.dumps(f)}\n\n" for f in frames))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test") as client:
        result = await quote(client)
    assert result.error and result.total is None
