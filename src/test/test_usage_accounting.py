import asyncio
from copy import deepcopy
from types import SimpleNamespace
import json
import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult, ChatGeneration
from agent.prompt_releases.usage import UsageRecorder, CURRENT_USAGE, tracked_model

PRICES = {"deepseek-flash": {"inputPerMillion":1,"outputPerMillion":2,"currency":"USD"}}

def finish(recorder, key, incoming=100, outgoing=20, model="deepseek-flash"):
    response = LLMResult(generations=[[ChatGeneration(message=AIMessage(content="fixture",
        usage_metadata={"input_tokens":incoming,"output_tokens":outgoing,"total_tokens":incoming+outgoing},
        response_metadata={"model_name":model}))]])
    recorder.on_llm_end(response,run_id=key)

def test_nested_calls_deduplicate_and_pin_prices(monkeypatch):
    monkeypatch.setenv("MODEL_PRICES_JSON",json.dumps(PRICES))
    usage=UsageRecorder()
    for key in ("main1","child","summary"):
        usage.on_chat_model_start({},[],run_id=key)
        finish(usage,key); finish(usage,key)
    monkeypatch.setenv("MODEL_PRICES_JSON","{}")
    result=usage.result()
    assert result["modelCalls"]==3 and result["inputTokens"]==300 and result["outputTokens"]==60
    assert result["costState"]=="complete" and result["estimatedCostUsd"]==pytest.approx(.00042)
    assert result["byModel"][0]["knownCosts"]["USD"] == pytest.approx(.00042)
    assert result["byModel"][0]["pricedCalls"] == 3
    assert result["accountingVersion"]=="invocation-v2"

def test_unknown_partial_and_zero_remain_different():
    usage=UsageRecorder(prices=PRICES)
    assert usage.result()["usageState"]=="not-applicable"
    usage.on_chat_model_start({},[],run_id="missing")
    assert usage.result()["usageState"]=="unavailable"
    finish(usage,"known")
    result=usage.result()
    assert result["usageState"]=="partial" and result["usageCalls"]==1 and result["modelCalls"]==2
    assert result["estimatedCostUsd"] is None and result["knownCosts"]["USD"]>0

def test_missing_price_or_mixed_currencies_never_inherit_defaults():
    usage=UsageRecorder(prices=PRICES)
    finish(usage,"unknown-price",model="deepseek-chat")
    assert usage.result()["usageState"]=="complete" and usage.result()["costState"]=="unavailable"
    prices={**PRICES,"deepseek-chat": {"inputPerMillion":2,"outputPerMillion":4,"currency":"CNY"}}
    usage=UsageRecorder(prices=prices)
    finish(usage,"usd");finish(usage,"cny",model="deepseek-chat")
    assert set(usage.result()["knownCosts"])=={"USD","CNY"}
    assert {g["model"]: list(g["knownCosts"]) for g in usage.result()["byModel"]} == {
        "deepseek-chat": ["CNY"], "deepseek-flash": ["USD"]}
    assert usage.result()["estimatedCost"] is None

def test_prechecks_have_their_own_scope():
    usage=UsageRecorder(prices=PRICES)
    guard=usage.scoped("guard");guard.on_chat_model_start({},[],run_id="guard");finish(guard,"guard")
    finish(usage,"main")
    assert usage.result()["modelCalls"]==2
    assert usage.result(scope="agent-only")["modelCalls"]==1
    assert {g["category"] for g in usage.result()["byModel"]}=={"agent","guard"}

@pytest.mark.asyncio
async def test_context_is_copied_to_threads_and_parallel_requests_do_not_share_callbacks():
    class Model:
        callbacks=[]
        def model_copy(self,update): return SimpleNamespace(**update)
    original=Model()
    async def run(key):
        usage=UsageRecorder(prices=PRICES); token=CURRENT_USAGE.set(usage)
        try:
            client=await asyncio.to_thread(tracked_model,original,"guard")
            client.callbacks[0].on_chat_model_start({},[],run_id=key)
            finish(client.callbacks[0],key)
            await asyncio.sleep(0)
            return usage.result()
        finally: CURRENT_USAGE.reset(token)
    a,b=await asyncio.gather(run("a"),run("b"))
    assert a["modelCalls"]==b["modelCalls"]==1 and original.callbacks==[] and CURRENT_USAGE.get() is None

def test_diagnostic_prometheus_and_release_observation_share_invocations():
    from agent.diagnostics import RequestDiagnostic, MODEL_TOKENS, MODEL_COST
    from agent.prompt_releases.observation import summarize
    d=RequestDiagnostic();d.owner='alice';d.outcome='success';d.usage=UsageRecorder(prices=PRICES)
    tokens=MODEL_TOKENS.labels('deepseek-flash','input')._value.get()
    cost=MODEL_COST.labels('USD')._value.get()
    for category in ('guard','classifier','agent','summary'):
        callback=d.usage.scoped(category);callback.on_chat_model_start({},[],run_id=category);finish(callback,category)
    before=d.usage.result(); diagnostic=d.finish()['usage']
    observed=summarize([{**before,'status':'success','route':'lightweight'}])
    assert before['inputTokens']==diagnostic['inputTokens']==observed['inputTokens']==400
    assert MODEL_TOKENS.labels('deepseek-flash','input')._value.get()-tokens==400
    assert MODEL_COST.labels('USD')._value.get()-cost==pytest.approx(diagnostic['estimatedCostUsd'])
    assert observed['estimatedCostUsd']==diagnostic['estimatedCostUsd']
    mixed=summarize([{**before,'status':'success','route':'lightweight'},
                     {**before,'status':'success','route':'lightweight','accountingVersion':'legacy'}])
    assert mixed['estimatedCostUsd'] is None and not mixed['comparableAccounting']
