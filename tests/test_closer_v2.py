from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4
import json
import pytest
from storage.database import initialise_schema, connection_scope
from storage.customer_repository import CustomerRepository
from customers.customer_service import CustomerService
from customers.closer_v2 import CloserV2Service, parse_bulk
from customers.closer_guardrails import GuardrailChecker
from customers.closer_drafter import Move, CodexDrafter

@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOSER_DESK_SEND_ENABLED", "true")
    path=tmp_path/'closer.sqlite'
    initialise_schema(path)
    now=datetime(2026,12,8,12,tzinfo=timezone.utc)
    s=CloserV2Service(CustomerService(CustomerRepository(path),mailboxes={}),lambda:now)
    yield s
    path.unlink(missing_ok=True)

def deal(s,number='+447700900123',source=''):
    c=s.customers.create_customer(name='Test Buyer',phone=number,source=source,location='Test Road, Testtown')
    return s.customers.create_enquiry(c['id'],title='Kitchen')

def message(number='+447700900123',chat='daniel',direction='in',text='Kitchen please'):
    return dict(chat_key=chat,phone_e164=number,chat_name='Daniel',direction=direction,ts='2026-12-08T10:00:00Z',text=text,attachment_names=['plan.pdf'])

def move(e,text='Would you like to arrange a call to discuss your project?',reason='Call booking'):
    return dict(deal_id=e['id'],action='message',channel='chrome',to='+447700900123',text=text,category='routine',ballpark=None,reason=reason)

def test_ingest_idempotency_exact_phone_and_outbound(service):
    e=deal(service); other=deal(service,'+447700900222')
    m=message(); service.ingest({'messages':[m,m]})
    rows=service.rows('SELECT * FROM whatsapp_messages')
    assert len(rows)==1 and rows[0]['deal_id']==e['id'] and rows[0]['source']=='chrome'
    assert json.loads(rows[0]['attachment_names'])==['plan.pdf']
    service.ingest({'messages':[message(direction='out')]})
    assert not service.ledger(e['id'])['they_wrote_last']
    assert not any(x['channel']=='whatsapp' for x in service.timeline(other['id']))

def test_unknown_triage_and_group(service):
    service.ingest({'messages':[message()]})
    assert len(service.rows('SELECT * FROM closer_triage'))==1
    assert len(service.customers.list_enquiries())==1
    with connection_scope(service.repo.db_path) as c:
        c.execute("INSERT INTO supplier_contacts(chat_id,label) VALUES ('group:Supplier Group A','SupplierA')")
    service.ingest({'messages':[message(None,'group:Supplier Group A')]})
    assert len(service.rows('SELECT * FROM closer_triage'))==1
    assert service.rows("SELECT * FROM whatsapp_messages WHERE chat_id='group:Supplier Group A'")[0]['deal_id'] is None

def test_desk_reservation_result_and_no_retry(service,monkeypatch):
    e=deal(service);service.ingest({'messages':[message()]})
    row=service.submit(move(e)); items=service.desk_outbox()
    assert [x['id'] for x in items]==[row['id']]
    assert service.desk_outbox()==[]
    service.desk_result(row['id'],'ambiguous',service.clock().isoformat(),'Chat row uncertain')
    assert service.desk_outbox()==[]
    with pytest.raises(ValueError): service.desk_result(row['id'],'sent',service.clock().isoformat(),'late')

def test_cold_and_quiet_block(service):
    e=deal(service);service.submit(move(e));assert service.desk_outbox()==[]
    service.ingest({'messages':[message()]})
    service.clock=lambda:datetime(2026,12,8,21,tzinfo=timezone.utc)
    assert service.desk_outbox()==[]

def test_form_consent_and_pacing(service,monkeypatch):
    e=deal(service,source='website form');service.ingest({'messages':[message()]});service.submit(move(e))
    monkeypatch.setenv('CLOSER_DESK_WA_MAX_PER_HOUR','0');assert service.desk_outbox()==[]
    monkeypatch.setenv('CLOSER_DESK_WA_MAX_PER_HOUR','15')
    monkeypatch.setenv('CLOSER_DESK_WA_MAX_PER_DAY','0');assert service.desk_outbox()==[]
    monkeypatch.setenv('CLOSER_DESK_WA_MAX_PER_DAY','40')
    item=service.desk_outbox()[0]
    service.desk_result(item['id'],'sent',service.clock().isoformat(),'Verified final row')
    assert any('Verified final row' in x['text'] for x in service.timeline(e['id']))
    assert service.desk_outbox()==[]

def test_approval_and_health(service):
    e=deal(service,source='Meta lead');service.ingest({'messages':[message()]});row=service.submit(move(e,'Delivered by 20 December'))
    assert row['category']=='approval' and service.desk_outbox()==[]
    service.approve(row['id']);assert service.desk_outbox()
    assert not service.desk_health()['desk_down']
    service.ingest({'messages':[message()]});assert not service.desk_health()['desk_down']
    service.clock=lambda:datetime(2026,12,11,12,tzinfo=timezone.utc)
    assert service.gaps()

@pytest.mark.parametrize('text,blocked,approval',[
    ('Delivered by 20 December',False,True),('Our fee is 5%',True,False),
    ('VAT number GB123456789',True,False),('Price is \u00a3100 ex VAT',True,True),
    ('Pay 25% deposit',True,True),('50% deposit / 50% after pre-shipment inspection',False,True),
    ('Daniel IKE-1MLG6L item \u00a31234',False,True)])
def test_guardrails_incidents(text,blocked,approval):
    m=move({'id':1},text);customer={'name':'Test Buyer','phone':m['to']}
    p=GuardrailChecker().check(m,{},customer,foreign=[{'reference':'IKE-1MLG6L','amounts':['\u00a31234']}],now=datetime(2026,12,8,12,tzinfo=timezone.utc))
    assert bool(p['blocked'])==blocked
    if approval: assert p['approval']

@pytest.mark.parametrize('text',['Test Road','Testtown','Buyer'])
def test_supplier_privacy(text):
    m=move({'id':1},text);m['action']='supplier_rfq'
    p=GuardrailChecker().check(m,{},dict(name='Test Buyer',location='Test Road, Testtown'),suppliers=[{'phone_e164':m['to']}])
    assert p['blocked']

def test_chaser_caps_and_ballpark(monkeypatch):
    now=datetime(2026,12,8,12,tzinfo=timezone.utc);m=move({'id':1},'Did you receive our quotation?','chaser')
    p=GuardrailChecker().check(m,{},dict(phone=m['to']),now=now,chasers=[now.isoformat()]*2)
    assert p['defer']
    m['ballpark']=dict(low=100,high=200,basis='rate card',confidence='LOW')
    assert GuardrailChecker().check(m,{},dict(phone=m['to']),now=now)['approval']

def test_bulk_and_runner_validation():
    assert parse_bulk('ok 1-3, 7 no')==[(1,'approve'),(2,'approve'),(3,'approve'),(7,'reject')]
    for bad in ['ok 3-1','1,1','ok 1 no','oops']:
        with pytest.raises(ValueError):parse_bulk(bad)
    m=move({'id':1});m['unexpected']=True
    with pytest.raises(ValueError):Move.model_validate(m)
    class Result: stdout=json.dumps(move({'id':2}))
    def fake(args,**kwargs):
        assert args[:5]==['codex','exec','--skip-git-repo-check','-s','read-only']
        return Result()
    with pytest.raises(ValueError):CodexDrafter(run=fake).draft({'ledger':{'id':1}})


def test_authenticated_ingest_api(service,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.auth as auth
    from api.closer_v2 import router,get_service
    monkeypatch.setattr(auth,'API_ACCESS_TOKEN','test-only')
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[get_service]=lambda:service
    client=TestClient(app)
    assert client.post('/deal-closer/whatsapp/ingest',json={'messages':[]}).status_code==401
    response=client.post('/deal-closer/whatsapp/ingest',headers={'Authorization':'Bearer test-only'},json={'messages':[message()]})
    assert response.status_code==200
    assert service.rows('SELECT count(*) n FROM whatsapp_messages')[0]['n']==1
    assert client.post('/deal-closer/whatsapp/ingest',headers={'Authorization':'Bearer test-only'},json={'messages':[dict(message(),direction='invalid')]}).status_code==422


def test_failed_result_never_reissued(service):
    e=deal(service,source='website form');service.ingest({'messages':[message()]});service.submit(move(e))
    ident=service.desk_outbox()[0]['id']
    service.desk_result(ident,'failed',service.clock().isoformat(),'No chat row sent')
    assert service.desk_outbox()==[]
    assert service.approvals()[0]['state']=='failed'


def test_migration_repeat_and_no_cloud_tables(service):
    initialise_schema(service.repo.db_path)
    names={r['name'] for r in service.rows("SELECT name FROM sqlite_master WHERE type='table'")}
    assert 'closer_outbox' in names
    assert 'whatsapp_templates' not in names and 'closer_webhooks' not in names


def test_local_runner_fake_client():
    from scripts.closer_runner import run
    from customers.closer_drafter import FakeDrafter
    class Response:
        def raise_for_status(self): pass
        def json(self): return [{'ledger':{'id':1}}]
    class Client:
        posted=[]
        def get(self,path): assert path=='/deal-closer/queue';return Response()
        def post(self,path,json): self.posted.append(json);return Response()
    client=Client();writer=FakeDrafter(move({'id':1}))
    assert run(client,writer)['submitted']==0 and not client.posted
    assert run(client,writer,dry_run=False)['submitted']==1


def test_nurture_after_three_unanswered_chasers(service):
    e=deal(service)
    with connection_scope(service.repo.db_path) as c:
        for i in range(3):
            c.execute("INSERT INTO closer_outbox(move_key,deal_id,channel,payload,category,guardrail_result,state,created_at,sent_at,chaser) VALUES (?,?,?,'{}','routine','{}','sent',?,?,1)",
                (str(i),e['id'],'chrome',service.clock().isoformat(),service.clock().isoformat()))
    service.nurture()
    assert service.repo.get('customer_enquiries',e['id'])['stage']=='nurture'


def test_ballpark_requires_exact_range(monkeypatch):
    monkeypatch.setenv('CLOSER_BALLPARK_AUTOSEND','true')
    now=datetime(2026,12,8,12,tzinfo=timezone.utc)
    text='Typically \u00a31,000-\u00a32,000; firm price once we have drawings/measurements'
    m=move({'id':1},text)
    m['ballpark']=dict(low=1000,high=2000,basis='local rate card',confidence='MEDIUM')
    checker=GuardrailChecker()
    assert checker.check(m,{},dict(phone=m['to']),now=now)['pass']
    m['text']+='; additional firm amount \u00a3500'
    assert checker.check(m,{},dict(phone=m['to']),now=now)['approval']


def test_unmapped_group_triage_does_not_duplicate_customers(service):
    service.ingest({'messages':[message(None,'group:Unknown',text='First'),message(None,'group:Unknown',text='Second')]})
    assert len(service.rows('SELECT * FROM closer_triage'))==1
    assert not service.customers.list_enquiries()


def test_owner_stage_change(service):
    e=deal(service);m=move(e,'priced');m['action']='stage_change'
    row=service.submit(m);service.approve(row['id']);service.send_tick()
    assert service.repo.get('customer_enquiries',e['id'])['stage']=='priced'
    m['text']='won'
    with pytest.raises(ValueError):Move.model_validate(m)


def test_email_switch_and_fake_zoho_path(service,monkeypatch):
    from customers.mailboxes import Mailbox
    e=deal(service)
    service.customers.update_customer(e['customer_id'],email='daniel@example.test')
    m=move(e);m.update(channel='email',to='daniel@example.test')
    class Fake:
        calls=[]
        def fetch_sent(self,*args):return []
        def send(self,payload):self.calls.append(payload);return 'fake-email:1'
    fake=Fake();service.email_box=Mailbox('sai@ikeng.online',fake,fake)
    row=service.submit(m)
    monkeypatch.setenv('EMAIL_SEND_ENABLED','false');service.send_tick();assert not fake.calls
    monkeypatch.setenv('EMAIL_SEND_ENABLED','true');service.send_tick()
    assert len(fake.calls)==1
    service.send_tick();assert len(fake.calls)==1
    assert service.rows('SELECT state FROM closer_outbox WHERE id=?',(row['id'],))[0]['state']=='sent'


def test_won_inspection_review_queue_is_idempotent(service):
    e=deal(service)
    service.customers.close_enquiry(e['id'],outcome='won',won_value=1000,close_note='Signed quote recorded')
    assert any(x['ledger']['id']==e['id'] for x in service.queue())
    m=move(e);m['action']='none';service.submit(m)
    assert not service.queue()
    service.customers.log(e['id'],'email_in','Inspection report received',occurred_at=service.clock().isoformat())
    assert service.queue()[0]['playbook']['stage']=='won'


@pytest.mark.parametrize('text,ok',[
    ("Hi Daniel, thanks. Friday works well for a call. What time suits you? I'm free most of the day.\n\nSai", True),
    ("Hi Theo, just checking you received the two sauna options we emailed. Happy to answer any questions.\n\nSai", True),
    ("Hi Daniel, I'll send the breakdown by Friday.", False),
    ("Hi Daniel, we can do this next week.", False),
    ("Hi Daniel, the kitchen is £8,250 delivered.", False),
    ("Hi Daniel, we can offer a discount if you order today.", False),
    ("Hi Daniel, it will be delivered by 20 December.", False),
    ("Hi Daniel, please pay the deposit today.", False),
])
def test_natural_routine_wording(text,ok):
    from datetime import datetime, timezone
    e={'id':1}; customer={'phone':'+447700900123','name':'Test Buyer'}
    m=dict(deal_id=1,action='message',channel='chrome',to='+447700900123',text=text,category='routine',ballpark=None,reason='Call booking')
    r=GuardrailChecker().check(m,e,customer,now=datetime(2026,12,8,12,tzinfo=timezone.utc))
    assert r['pass'] is ok, r


def test_long_or_approval_category_not_routine():
    from datetime import datetime, timezone
    customer={'phone':'+447700900123'}
    base=dict(deal_id=1,action='message',channel='chrome',to='+447700900123',ballpark=None,reason='x')
    now=datetime(2026,12,8,12,tzinfo=timezone.utc)
    assert not GuardrailChecker().check({**base,'text':'Thanks again for your time today and the details you shared. '*20,'category':'routine'},{'id':1},customer,now=now)['pass']
    assert not GuardrailChecker().check({**base,'text':'Hi Daniel, thanks.','category':'approval'},{'id':1},customer,now=now)['pass']
