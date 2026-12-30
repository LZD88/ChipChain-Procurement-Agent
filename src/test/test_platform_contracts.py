"""Executable checks for the declared API, version negotiation and file reference."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from opensandbox.adapters.filesystem_adapter import FilesystemAdapter, ConnectionConfig, SandboxEndpoint

from agent.backends.custom_opensandbox import OpenSandboxBackend
from scripts.verify_contracts import verify_contracts

ROOT = Path(__file__).resolve().parents[2]
AGENT = json.loads((ROOT / "contracts/platform.json").read_text(encoding="utf-8"))


def test_http_operations_exist_on_the_intended_service_only():
    from api_view.evaluation_main import app as evaluation
    from api_view.web_main import app as chat
    from api_view.release_main import app as release

    routes = {key: app.openapi()["paths"] for key, app in
              (("online", chat), ("evaluation.http", evaluation), ("release.http", release))}
    for name, contract in AGENT["provides"].items():
        expected = routes.get(name, routes["online"])
        for operation in contract["operations"]:
            verb, route = operation.split(" ")
            assert verb.lower() in expected[route]
            assert all(route not in other for other in routes.values() if other is not expected)


def test_compatible_additions_pass_but_major_upgrade_and_lost_guarantees_block_release(tmp_path):
    def store(role, document):
        target = tmp_path / role / "contracts/platform.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(document), encoding="utf-8")
        return target.parents[1]

    def manifest(role, provides, requires):
        return {"format": 1, "repository": role, "provides": provides, "requires": requires}

    needs = copy.deepcopy(AGENT["requires"])
    orders = needs["orders.http"]
    major, minor, _ = map(int, orders["version"].split("."))
    orders.update(version=f"{major}.{minor + 1}.0")
    orders["operations"].append("GET /api/orders/statistics")
    erp = manifest("erp", {"orders.http": orders}, {})
    roots = (store("agent", AGENT), store("erp", erp),
             store("center", manifest("center", {}, {k: v for k, v in AGENT["provides"].items() if k.endswith(".http")})),
             store("lab", manifest("lab", {"sandbox.files": needs["sandbox.files"]}, {})))
    assert not verify_contracts(*roots)
    orders["version"] = f"{major + 1}.0.0"
    orders["guarantees"].remove("Idempotency-Key")
    store("erp", erp)
    errors = verify_contracts(*roots)
    assert any(orders["version"] in issue for issue in errors)
    assert any("Idempotency-Key" in issue for issue in errors)


@pytest.mark.asyncio
async def test_sandbox_sdk_preserves_bytes_and_result_order(tmp_path):
    # Real SDK multipart encoding, only the remote file service is local to this test.
    remote = FastAPI()

    @remote.post("/files/upload")
    async def upload(request: Request):
        async with request.form() as form:
            for info, data in zip(form.getlist("metadata"), form.getlist("file"), strict=True):
                path = json.loads(await info.read())["path"]
                (tmp_path / Path(path).name).write_bytes(await data.read())
        return Response(status_code=200)

    @remote.get("/files/download")
    async def download(path: str):
        return Response((tmp_path / Path(path).name).read_bytes())

    async with httpx.ASGITransport(app=remote) as transport:
        adapter = FilesystemAdapter(ConnectionConfig(transport=transport), SandboxEndpoint(endpoint="127.0.0.1:9"))
        backend = OpenSandboxBackend(sandbox=SimpleNamespace(id="contract", files=adapter))
        paths = ["/part.bin", "relative", "/empty"]
        payload = b"\xff\x00\x8a"
        uploads = await backend.aupload_files(list(zip(paths, [payload, b"a", b""], strict=True)))
        downloads = await backend.adownload_files(paths)
        for result in (uploads, downloads):
            assert [item.path for item in result] == paths
            assert [item.error for item in result] == [None, "invalid_path", None]
        assert [item.content for item in downloads] == [payload, None, b""]
