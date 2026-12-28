"""Validate failure accounting at the HTTP boundary without launching a benchmark."""
import json
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from benchmark_chat import distribution, quote, stage_timings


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


def test_nested_stage_time_counts_only_measured_requests_without_double_counting():
    values = stage_timings([[{"stage": "tool", "start": 0.1, "end": 0.5},
                             {"stage": "tool", "start": 0.2, "end": 0.4}], []])
    assert values["tool"] == {"samples": 1, "p50": 400, "p95": 400, "p99": 400}
