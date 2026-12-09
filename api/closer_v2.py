"""Authenticated queue, ledger and approval controls."""
from typing import Literal
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from pydantic import BaseModel, Field
from api.auth import require_api_token
from api.customers import get_customer_service, _call
from customers.closer_v2 import CloserV2Service
from customers.closer_drafter import Move
router=APIRouter(tags=['Deal closer v2'],dependencies=[Depends(require_api_token)])
def get_service(customers=Depends(get_customer_service)): return CloserV2Service(customers)

@router.get('/deal-closer/ratecards')
def ratecards(service=Depends(get_service)):
    from customers.closer_ratecards import Ratecards
    return Ratecards(service.repo.db_path).list()

@router.post('/deal-closer/ratecards')
def upload_ratecard(file: UploadFile = File(...), service=Depends(get_service)):
    from customers.closer_ratecards import Ratecards, MAX_BYTES
    try:
        return Ratecards(service.repo.db_path).upload(file.filename, file.file.read(MAX_BYTES+1))
    except Exception:
        raise HTTPException(status_code=400,detail='Invalid rate card; upload readable xlsx, pdf or UTF-8 txt, up to 10 MiB') from None

@router.get('/deal-closer/queue')
def queue(service=Depends(get_service)): return service.queue()
@router.get('/deal-closer/whatsapp/gaps')
def gaps(service=Depends(get_service)): return service.gaps()
@router.get('/deals/{deal_id}/timeline')
def timeline(deal_id:int,service=Depends(get_service)): return _call(service.timeline,deal_id)
@router.get('/deal-closer/today')
def today(service=Depends(get_service)): return service.close_list()
@router.post('/deal-closer/moves')
def moves(body:Move,service=Depends(get_service)): return _call(service.submit,body.model_dump())
@router.get('/deal-closer/approvals')
def approvals(service=Depends(get_service)): return service.approvals()
class Review(BaseModel):
    decision: Literal['approve','reject','edit']
    text: str | None = Field(default=None,max_length=10000)
class Bulk(BaseModel):
    command: str = Field(max_length=2000)
@router.post('/deal-closer/approvals/bulk')
def bulk(body:Bulk,service=Depends(get_service)): return _call(service.bulk,body.command)
@router.post('/deal-closer/approvals/routine')
def routine(service=Depends(get_service)):
    return [service.approve(x['id']) for x in service.approvals() if x['category']=='routine' and x['state']=='queued' and service._policy(x['payload'])['pass']]
@router.post('/deal-closer/approvals/{move_id}')
def review(move_id:int,body:Review,service=Depends(get_service)): return _call(service.approve,move_id,body.decision,body.text)
class LedgerUpdate(BaseModel):
    stage: Literal['new','qualified','priced','proposal','decision','nurture'] | None = None
    est_value_gbp: float | None = Field(default=None,ge=0)
    blocker_party: Literal['customer','supplier','owner','none'] | None = None
    blocker_note: str | None = None
    deadline_hook: str | None = None
    deadline_at: str | None = None
    owner_approved_lead_time: str | None = None
@router.patch('/deals/{deal_id}')
def update(deal_id:int,body:LedgerUpdate,service=Depends(get_service)):
    values=body.model_dump(exclude_unset=True)
    if values.get('stage'): values['stage_entered_at']=service.clock().isoformat()
    _call(service.repo.get,'customer_enquiries',deal_id)
    if values: _call(service.repo.update,'customer_enquiries',deal_id,**values)
    return service.ledger(deal_id)

class IngestMessage(BaseModel):
    chat_key: str = Field(min_length=1,max_length=500)
    phone_e164: str | None = None
    chat_name: str = Field(max_length=500)
    direction: Literal['in','out']
    ts: str
    text: str = Field(max_length=50000)
    attachment_names: list[str] = Field(default_factory=list,max_length=100)
class Ingest(BaseModel):
    messages: list[IngestMessage] = Field(max_length=500)
@router.post('/deal-closer/whatsapp/ingest')
def ingest(body:Ingest,service=Depends(get_service)): return _call(service.ingest,body.model_dump())
@router.get('/deal-closer/desk/outbox')
def desk(service=Depends(get_service)): return _call(service.desk_outbox)
class DeskResult(BaseModel):
    status: Literal['sent','failed','ambiguous']
    sent_at: str
    evidence_text: str = Field(min_length=1,max_length=10000)
@router.post('/deal-closer/desk/outbox/{ident}/result')
def desk_result(ident:int,body:DeskResult,service=Depends(get_service)):
    return _call(service.desk_result,ident,**body.model_dump())


def instant(service):
    from customers.closer_instant import FastCloserService
    return FastCloserService(service.customers,service.clock,closer=service)

@router.post('/deal-closer/kick',status_code=202)
def kick(service=Depends(get_service)):
    from customers.closer_instant import coordinator
    return {'status':coordinator.kick(instant(service).run)}

@router.get('/deal-closer/alerts')
def alerts(since: str | None=None,service=Depends(get_service)):
    from customers.closer_alerts import CloserAlerts
    return CloserAlerts(service.repo,service.clock).list(since)

class Heartbeat(BaseModel):
    status: Literal['watching','stopped','error','logged_out']
    error: str = Field(default='',max_length=200)

@router.post('/deal-closer/desk/heartbeat')
def heartbeat(body:Heartbeat,service=Depends(get_service)):
    return instant(service).heartbeat(body.status,body.error)
@router.get('/deal-closer/desk/chats')
def desk_chats(service=Depends(get_service)):
    return service.rows("SELECT DISTINCT chat_id AS chat_key,chat_name,phone_e164 FROM whatsapp_messages WHERE deal_id IS NOT NULL AND phone_e164 IS NOT NULL AND direction='in'")
