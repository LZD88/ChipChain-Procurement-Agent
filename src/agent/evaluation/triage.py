"""Append-audited annotations; immutable cases and replay resolution stay authoritative."""
import json
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field,model_validator
from agent.evidence_sanitizer import reject_secret_bearing
from agent.data_domains import online
from agent.evaluation.repository import EvaluationConflictError,EvaluationRepository

DDL={
 'evaluation_annotations':'''CREATE TABLE IF NOT EXISTS evaluation_annotations (
 resource_key VARCHAR(180) PRIMARY KEY, annotation_json JSON NOT NULL, revision INT NOT NULL,
 updated_by VARCHAR(32) NOT NULL, updated_at DATETIME(6) NOT NULL
 ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin'''}

class TriageUpdate(BaseModel):
 model_config=ConfigDict(extra='forbid')
 revision:int=Field(ge=0)
 assignee:str|None=Field(None,pattern=r'^[a-z0-9_-]{2,32}$')
 reason:Literal['unclassified','quality','safety','environment','timeout','budget','data']='unclassified'
 status:Literal['OPEN','IN_PROGRESS','READY_FOR_VERIFICATION']='OPEN'
 note:str=Field(default='',max_length=1000)
 @model_validator(mode='after')
 def safe(self):reject_secret_bearing(self.model_dump());return self

class ReviewUpdate(BaseModel):
 model_config=ConfigDict(extra='forbid')
 revision:int=Field(ge=0)
 verdict:Literal['ACCEPTABLE','NEEDS_WORK','UNCERTAIN']
 note:str=Field(default='',max_length=1000)
 @model_validator(mode='after')
 def safe(self):reject_secret_bearing(self.model_dump());return self

async def annotation(storage,key):
 async with storage.cursor() as cur:
  await cur.execute('SELECT annotation_json,revision,updated_by,updated_at FROM evaluation_annotations WHERE resource_key=%s',(key,));row=await cur.fetchone()
 return annotation_data(row)


def annotation_data(row):
 if not row:return {'revision':0}
 data=json.loads(row['annotation_json']) if isinstance(row['annotation_json'],str) else row['annotation_json']
 return {**data,'revision':row['revision'],'updatedBy':row['updated_by'],'updatedAt':row['updated_at']}

async def save_annotation(storage,key,body,actor):
 data=body.model_dump(exclude={'revision'})
 if data.get('assignee'):
  async with online(storage).cursor() as cur:
   await cur.execute('SELECT username FROM app_users WHERE username=%s',(data['assignee'],))
   if not await cur.fetchone():raise ValueError('负责人账号不存在')
 async with storage.cursor(transaction=True) as cur:
  if body.revision==0:
   await cur.execute('INSERT IGNORE INTO evaluation_annotations(resource_key,annotation_json,revision,updated_by,updated_at) VALUES(%s,%s,1,%s,UTC_TIMESTAMP(6))',(key,json.dumps(data,ensure_ascii=False),actor))
  else:
   await cur.execute('UPDATE evaluation_annotations SET annotation_json=%s,revision=revision+1,updated_by=%s,updated_at=UTC_TIMESTAMP(6) WHERE resource_key=%s AND revision=%s',(json.dumps(data,ensure_ascii=False),actor,key,body.revision))
  if cur.rowcount!=1:raise EvaluationConflictError('处理记录已更新，请刷新后再保存')
  await cur.execute("INSERT INTO evaluation_audit_events(actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at) VALUES(%s,'ANNOTATION_UPDATE','EVALUATION_ANNOTATION',%s,'SUCCESS',%s,UTC_TIMESTAMP(6))",(actor,key,json.dumps({'revision':body.revision+1,'annotation':data},ensure_ascii=False)))
 return {**data,'revision':body.revision+1,'updatedBy':actor}

async def reviews_for_run(storage,run_id):
 async with storage.cursor() as cur:
  await cur.execute('SELECT resource_key,annotation_json,revision,updated_by FROM evaluation_annotations WHERE resource_key LIKE %s',(f'review:{run_id}:%',));rows=await cur.fetchall()
 return {r['resource_key'].split(':',2)[2]:{**(json.loads(r['annotation_json']) if isinstance(r['annotation_json'],str) else r['annotation_json']),'revision':r['revision'],'updatedBy':r['updated_by']} for r in rows}
