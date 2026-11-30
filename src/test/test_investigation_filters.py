import httpx,pytest
from fastapi import FastAPI
from api_view.auth import require_user
from agent.diagnostics import RequestDiagnostic,DiagnosticStore
from agent.prompt_releases.usage import UsageRecorder
from test_usage_accounting import finish,PRICES
from test_prompt_repository_mysql import prompt_db

@pytest.mark.asyncio
async def test_filters_preserve_owner_scope_and_legacy(prompt_db,monkeypatch):
 from api_view.api import diagnostics
 monkeypatch.setattr(diagnostics,'mysql_storage',prompt_db)
 app=FastAPI();app.include_router(diagnostics.router,prefix='/api');app.dependency_overrides[require_user]=lambda:'alice'
 store=DiagnosticStore(prompt_db);ids=[]
 for owner in ['alice','bob','alice']:
  d=RequestDiagnostic();d.owner=owner;d.route='sandbox';d.outcome='failure' if len(ids)==0 else 'success'
  d.on_tool_start({'name':'inventory_query'},'private-input',run_id='tool');d.on_tool_error(RuntimeError('private-error'),run_id='tool')
  d.usage=UsageRecorder(prices=PRICES);finish(d.usage,'model');summary=d.finish();summary['durationSeconds']=15 if not ids else 1;ids.append(d.request_id);await store.persist(summary)
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
  result=(await client.get('/api/diagnostics/requests?model=deepseek-flash&tool_error=true&min_duration=10&outcome=failure&sort=slowest')).json();assert result['total']==1 and result['items'][0]['requestId']==ids[0]
  assert (await client.get('/api/diagnostics/requests?request_id='+ids[1])).json()['items']==[]
  assert (await client.get('/api/diagnostics/requests?model=deepseek%')).json()['total']==0
  assert (await client.get('/api/diagnostics/requests?start=2030-01-01T00:00:00Z&end=2020-01-01T00:00:00Z')).status_code==422
  assert (await client.get('/api/diagnostics/requests?size=101')).status_code==422
  detail=(await client.get('/api/diagnostics/requests/'+ids[0])).json();assert detail['toolErrors']==1 and detail['stages'][0]['name']=='inventory_query'
  assert 'private-input' not in str(detail) and 'private-error' not in str(detail)
