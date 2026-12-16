"""Request-pinned invocation accounting. No provider or runtime imports."""
from contextvars import ContextVar
import copy
import hashlib
import json
import math
import os
import threading
import time

from langchain_core.callbacks import BaseCallbackHandler

CURRENT_USAGE = ContextVar("request_usage", default=None)
ACCOUNTING_VERSION = "invocation-v2"
CATEGORIES = {"agent", "guard", "classifier", "summary"}


def price_configuration():
    try:
        data = json.loads(os.getenv("MODEL_PRICES_JSON", "{}"))
        if not isinstance(data, dict):
            return {}
        result = {}
        for model, price in data.items():
            incoming, outgoing = price["inputPerMillion"], price["outputPerMillion"]
            currency = price["currency"]
            if (all(isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 for v in (incoming, outgoing))
                    and isinstance(currency, str) and len(currency) == 3 and currency.isascii() and currency.isupper()):
                result[model] = {"inputPerMillion": incoming, "outputPerMillion": outgoing, "currency": currency}
        return result
    except (ValueError, TypeError, KeyError):
        return {}


def aggregate_usage(samples):
    """Aggregate frozen invocation summaries without repricing or merging currencies."""
    samples = list(samples)
    known = [s for s in samples if isinstance(s, dict) and s.get('accountingVersion') == ACCOUNTING_VERSION]
    groups, costs = {}, {}
    for sample in known:
        for currency, amount in sample.get('knownCosts', {}).items():
            costs[currency] = costs.get(currency, 0) + amount
        for item in sample.get('byModel', []):
            key = (item['model'], item['category'])
            group = groups.setdefault(key, {'model':key[0],'category':key[1], 'modelCalls':0,'usageCalls':0,'inputTokens':0,'outputTokens':0})
            for field in ('modelCalls','usageCalls','inputTokens','outputTokens'):group[field] += item.get(field,0)
    calls=sum(s.get('modelCalls',0) for s in known)
    usage_calls=sum(s.get('usageCalls',0) for s in known)
    priced=sum(s.get('pricedCalls',0) for s in known)
    no_calls=bool(samples) and len(known)==len(samples) and calls==0
    complete=len(known)==len(samples) and bool(samples) and usage_calls==calls and not no_calls
    cost_complete=complete and priced==calls and len(costs)==1
    return {'accountingVersion':ACCOUNTING_VERSION, 'accountingScopes':sorted({s.get('accountingScope','unknown') for s in known}),
        'priceFingerprints':sorted({s.get('priceFingerprint','unknown') for s in known}),
        'sampleCount':len(samples),'collectedSamples':len(known),'modelCalls':calls,'usageCalls':usage_calls,'pricedCalls':priced,
        'inputTokens':sum(s.get('inputTokens') or 0 for s in known) if usage_calls else None,
        'outputTokens':sum(s.get('outputTokens') or 0 for s in known) if usage_calls else None,
        'usageState':'not-applicable' if no_calls else 'complete' if complete else 'partial' if usage_calls else 'unavailable',
        'costState':'not-applicable' if no_calls else 'complete' if cost_complete else 'partial' if costs else 'unavailable',
        'knownCosts':costs,'estimatedCost':next(iter(costs.values())) if cost_complete else None,
        'currency':next(iter(costs)) if cost_complete else None,'byModel':list(groups.values())}


class UsageRecorder(BaseCallbackHandler):
    def __init__(self, *, prices=None):
        self.started = time.perf_counter()
        self.calls = {}
        self.models = {}
        self.categories = {}
        self.lock = threading.RLock()
        self.first_token_seconds = None
        self.prices = copy.deepcopy(price_configuration() if prices is None else prices)
        self.price_fingerprint = hashlib.sha256(json.dumps(self.prices, sort_keys=True).encode()).hexdigest()

    def scoped(self, category):
        return CategorizedUsage(self, category)

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        invocation = kwargs.get("invocation_params") or {}
        category = (kwargs.get("metadata") or {}).get("accountingCategory", "agent")
        with self.lock:
            key = str(run_id)
            self.calls.setdefault(key, None)
            self.models.setdefault(key, str(invocation.get("model") or invocation.get("model_name") or "unknown")[:100])
            self.categories.setdefault(key, category if category in CATEGORIES else "agent")

    def on_llm_new_token(self, token, **kwargs):
        with self.lock:
            if token and self.first_token_seconds is None:
                self.first_token_seconds = time.perf_counter() - self.started

    def on_llm_end(self, response, *, run_id, **kwargs):
        usage, model = None, None
        for group in getattr(response, "generations", []):
            for generation in group:
                message = getattr(generation, "message", None)
                metadata = getattr(message, "response_metadata", None) or {}
                model = metadata.get("model_name") or metadata.get("model") or model
                current = getattr(message, "usage_metadata", None) or metadata.get("token_usage")
                if current is not None:
                    usage = self._usage(current)
        output = getattr(response, "llm_output", None) or {}
        model = model or output.get("model_name") or output.get("model")
        if usage is None and output.get("token_usage") is not None:
            usage = self._usage(output["token_usage"])
        with self.lock:
            key = str(run_id)
            if usage is not None or key not in self.calls:
                self.calls[key] = usage
            if model:
                self.models[key] = str(model)[:100]
            self.models.setdefault(key, "unknown")
            self.categories.setdefault(key, "agent")

    @staticmethod
    def _usage(value):
        incoming = value.get("input_tokens", value.get("prompt_tokens"))
        outgoing = value.get("output_tokens", value.get("completion_tokens"))
        if all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (incoming, outgoing)):
            return incoming, outgoing
        return None

    def result(self, *, scope="including-prechecks"):
        with self.lock:
            calls = [(k, v) for k, v in self.calls.items()
                     if scope != "agent-only" or self.categories.get(k, "agent") not in {"guard", "classifier"}]
            models, categories = dict(self.models), dict(self.categories)
        known = [v for _, v in calls if v is not None]
        grouped, costs, priced_calls = {}, {}, 0
        for key, usage in calls:
            model, category = models.get(key, "unknown"), categories.get(key, "agent")
            group = grouped.setdefault((model, category), {"model": model, "category": category,
                "modelCalls": 0, "usageCalls": 0, "inputTokens": 0, "outputTokens": 0,
                "pricedCalls": 0, "knownCosts": {}})
            group["modelCalls"] += 1
            if usage is None:
                continue
            group["usageCalls"] += 1
            group["inputTokens"] += usage[0]
            group["outputTokens"] += usage[1]
            price = self.prices.get(model)
            if price:
                amount = (usage[0] * price["inputPerMillion"] + usage[1] * price["outputPerMillion"]) / 1_000_000
                currency = price["currency"]
                costs[currency] = costs.get(currency, 0) + amount
                group["pricedCalls"] += 1
                group["knownCosts"][currency] = group["knownCosts"].get(currency, 0) + amount
                priced_calls += 1
        complete = bool(calls) and len(known) == len(calls)
        cost_complete = complete and priced_calls == len(calls) and len(costs) == 1
        return {"accountingVersion": ACCOUNTING_VERSION, "accountingScope": scope,
            "durationSeconds": time.perf_counter() - self.started, "firstTokenSeconds": self.first_token_seconds,
            "modelCalls": len(calls), "usageCalls": len(known), "pricedCalls": priced_calls,
            "usageState": "not-applicable" if not calls else "complete" if complete else "partial" if known else "unavailable",
            "inputTokens": sum(v[0] for v in known) if known else None,
            "outputTokens": sum(v[1] for v in known) if known else None,
            "costState": "not-applicable" if not calls else "complete" if cost_complete else "partial" if costs else "unavailable",
            "knownCosts": costs, "currency": next(iter(costs)) if cost_complete else None,
            "estimatedCost": next(iter(costs.values())) if cost_complete else None,
            "estimatedCostUsd": costs.get("USD") if cost_complete and "USD" in costs else None,
            "priceFingerprint": self.price_fingerprint, "priceSource": "server:MODEL_PRICES_JSON",
            "byModel": list(grouped.values())}


class CategorizedUsage(BaseCallbackHandler):
    def __init__(self, recorder, category):
        self.recorder = recorder
        self.category = category if category in CATEGORIES else "agent"
    def on_chat_model_start(self, serialized, messages, **kwargs):
        kwargs["metadata"] = {**(kwargs.get("metadata") or {}), "accountingCategory": self.category}
        self.recorder.on_chat_model_start(serialized, messages, **kwargs)
    def on_llm_end(self, response, **kwargs):
        self.recorder.on_llm_end(response, **kwargs)
    def on_llm_new_token(self, token, **kwargs):
        self.recorder.on_llm_new_token(token, **kwargs)


def tracked_model(model, category):
    """Copy the cached client, never attach request state to the cache."""
    recorder = CURRENT_USAGE.get()
    if recorder is not None and hasattr(model, "model_copy"):
        from agent.diagnostics import CURRENT_DIAGNOSTIC
        diagnostic = CURRENT_DIAGNOSTIC.get()
        callbacks = [*(getattr(model, "callbacks", None) or []), recorder.scoped(category)]
        if diagnostic: callbacks.append(diagnostic)
        return model.model_copy(update={"callbacks": callbacks})
    return model
