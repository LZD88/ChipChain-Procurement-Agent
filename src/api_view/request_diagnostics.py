"""Pure ASGI wrapper: finalizes after the complete stream, including disconnects."""
import asyncio
from agent.diagnostics import RequestDiagnostic, CURRENT_DIAGNOSTIC
from agent.prompt_releases.usage import CURRENT_USAGE
from agent.diagnostics import DIAGNOSTIC_WRITES


class RequestDiagnosticsMiddleware:
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/api/chat/stream" or path.endswith("/resume") and path.startswith("/api/chat/")):
            return await self.app(scope,receive,send)
        diagnostic = RequestDiagnostic()
        if path.endswith("/resume"): diagnostic.route = "resume"
        scope.setdefault("state",{})["diagnostic"] = diagnostic
        diagnostic_token = CURRENT_DIAGNOSTIC.set(diagnostic)
        usage_token = CURRENT_USAGE.set(diagnostic.usage)
        async def observed_send(message):
            if message["type"] == "http.response.start":
                message = {**message,"headers":[*message.get("headers",[]),(b"x-request-id",diagnostic.request_id.encode())]}
                if message["status"] >= 400: diagnostic.outcome = "rejected" if message["status"] < 500 else "failure"
            elif message["type"] == "http.response.body" and message.get("body") and diagnostic.first_event is None:
                diagnostic.first_event = diagnostic.clock()-diagnostic.started
            await send(message)
        try:
            await self.app(scope,receive,observed_send)
        except asyncio.CancelledError:
            diagnostic.outcome = "cancelled"
            raise
        except Exception:
            diagnostic.outcome = "failure"
            raise
        finally:
            try:
                if diagnostic.owner:
                    try:
                        summary = diagnostic.finish()
                        writer = getattr(scope.get("app",None).state,"diagnostic_store",None) if scope.get("app") else None
                        if writer: writer.submit(summary)
                    except Exception:
                        DIAGNOSTIC_WRITES.labels("finalize_failed").inc()
            finally:
                CURRENT_USAGE.reset(usage_token)
                CURRENT_DIAGNOSTIC.reset(diagnostic_token)
