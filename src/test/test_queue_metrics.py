from unittest.mock import AsyncMock
import math
import pytest
from api_view import queue_metrics as metrics

@pytest.mark.asyncio
async def test_queue_metrics_publish_finite_fresh_values_and_missing_not_zero(monkeypatch):
    status={'workers':[{'online':True},{'online':False}],'modes':{'a':{'oldestWaitingSeconds':25},'b':{'oldestWaitingSeconds':0}}}
    monkeypatch.setattr(metrics,'queue_status',AsyncMock(return_value=status))
    sampler=metrics.QueueMetrics(object());await sampler.sample()
    assert metrics.WORKERS._value.get()==1 and metrics.OLDEST._value.get()==25
    monkeypatch.setattr(metrics,'queue_status',AsyncMock(side_effect=RuntimeError('offline')))
    await sampler.sample();assert math.isnan(metrics.WORKERS._value.get()) and metrics.AVAILABLE._value.get()==0
    sampler.start();await sampler.close()
