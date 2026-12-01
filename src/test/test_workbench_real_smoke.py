"""Opt-in tiny real provider run, confined to disposable evaluation fixtures."""
import os,pytest
from test_prompt_repository_mysql import prompt_db
from agent.evaluation.workbench import Workbench,TaskRequest
from agent.evaluation.worker import execute_run
from agent.prompt_releases.service import PromptReleaseService

@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('CHIP_WORKBENCH_REAL_SMOKE')!='true',reason='opt-in paid provider smoke')
async def test_real_answer_and_advisory_review_in_disposable_database(prompt_db):
 from agent.platform.runtime import runtime_configuration
 await runtime_configuration.refresh()
 await PromptReleaseService(prompt_db).initialize('alice')
 environment={k:v for k,v in os.environ.items() if k not in {'JAVA_API_USERNAME','JAVA_API_PASSWORD','ERP_API_TOKEN','ERP_MCP_URL'}}
 wb=Workbench(prompt_db);task=await wb.create_task(TaskRequest(scenarioIds=['light-chat'],repetitions=1,advisoryJudge=True),'alice')
 await wb.repository.claim_next_run(worker_id='real-smoke')
 await execute_run(wb.repository,task['runId'],claim_token='real-smoke',environment=environment)
 report=await wb.repository.get_report(task['runId'])
 assert report['status']=='COMPLETED' and len(report['cases'])==1,{k:report['aggregate'].get(k) for k in ('reason','errorType')}
 result=report['cases'][0]['result']
 assert result['usage']['accountingVersion']=='invocation-v2' and result['usage']['modelCalls']>=1
 assert result['advisoryReview']['status']=='AVAILABLE'
 assert result['advisoryReview']['usage']['modelCalls']==1
 assert any(m['name']=='advisory_review_cost' for m in report['metrics'])
 assert report['aggregate']['productionMutations']==0
