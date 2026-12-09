"""Cloud drafter tests: injected SDK fakes only; no credentials or network."""
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import anthropic
import httpx
import pytest
from customers.closer_drafter import ClaudeApiDrafter, Move, DrafterRefused
from customers.closer_v2 import CloserV2Service
from customers.customer_service import CustomerService
from storage.customer_repository import CustomerRepository
from storage.database import initialise_schema, connection_scope, get_schema_version


def move(ident=1, **values):
    return dict(deal_id=ident, action='none', channel='manual', to='', text='',
                category='routine', ballpark=None, reason='Wait for customer', **values)


def response(data=None, stop='end_turn', **usage):
    return NS(stop_reason=stop, content=[NS(type='text', text=json.dumps(data or move()))],
              usage=NS(input_tokens=100, output_tokens=50, cache_read_input_tokens=20,
                       cache_creation_input_tokens=30, **usage), _request_id='req_fake')


class SDK:
    def __init__(self, *results):
        self.results=list(results)
        self.calls=[]
        self.messages=NS(create=self.create)
        self.beta=NS(messages=NS(create=self.fallback))

    def create(self, **params):
        self.calls.append(params)
        result=self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def fallback(self, **params):
        return self.create(**params)


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv('EMAIL_SEND_ENABLED','false')
    monkeypatch.setenv('DRAFTER','claude_api')
    monkeypatch.setenv('CLOSER_LLM_DAILY_USD_MAX','5')
    monkeypatch.setenv('CLOSER_LLM_PRICE_IN','4')
    monkeypatch.setenv('CLOSER_LLM_PRICE_OUT','20')
    path=tmp_path/'cloud.sqlite'
    initialise_schema(path)
    now=datetime(2026,12,8,12,tzinfo=timezone.utc)
    service=CloserV2Service(CustomerService(CustomerRepository(path),mailboxes={}),lambda:now)
    c=service.customers.create_customer(name='Test',email='test@example.test')
    service.customers.create_enquiry(c['id'],title='Kitchen')
    return service


def test_request_contract_and_pydantic(monkeypatch):
    monkeypatch.delenv('CLOSER_LLM_MODEL',raising=False)
    monkeypatch.delenv('CLOSER_LLM_EFFORT',raising=False)
    sdk=SDK(response())
    result=ClaudeApiDrafter(client=sdk).draft({'ledger':{'id':1}})
    assert result.deal_id==1
    p=sdk.calls[0]
    assert p['system'][0]['cache_control']=={'type':'ephemeral'}
    assert p['model']=='claude-opus-5-5'
    assert p['output_config']=={'effort':'medium','format':{'type':'json_schema','schema':anthropic.transform_schema(Move)}}
    assert not {'thinking','temperature','top_p','budget_tokens'} & p.keys()
    assert [m['role'] for m in p['messages']]==['user']
    for bad in [dict(move(), unexpected=True),dict(move(),deal_id=2),dict(move(),action='close'),
                dict(move(),ballpark={'low':200,'high':100,'basis':'guide','confidence':'LOW'})]:
        with pytest.raises(ValueError):
            ClaudeApiDrafter(client=SDK(response(bad))).draft({'ledger':{'id':1}})


def test_refusal_is_approval_and_fallback_counted(service):
    class Refusal:
        stop_reason='refusal'
        usage=None
        @property
        def content(self):
            raise AssertionError('Refusal content must never be read')
    sdk=SDK(Refusal(),Refusal())
    service.drafter=ClaudeApiDrafter(client=sdk)
    service.tick()
    cards=service.approvals()
    assert len(cards)==1 and cards[0]['category']=='approval'
    assert cards[0]['payload']['reason']=='drafter refused'
    assert cards[0]['state']=='queued'
    assert sdk.calls[1]['betas']==['server-side-fallback-2026-07-01']
    assert sdk.calls[1]['fallbacks']=='default'
    assert len(service.rows('SELECT * FROM closer_llm_usage'))==2
    service.draft_tick()
    assert len(sdk.calls)==2


def test_fallback_can_succeed():
    sdk=SDK(response(stop='refusal'),response())
    assert ClaudeApiDrafter(client=sdk).draft({'ledger':{'id':1}}).action=='none'


def test_invalid_output_never_sent(service):
    service.drafter=ClaudeApiDrafter(client=SDK(response(dict(move(),deal_id=999))))
    service.tick()
    card=service.approvals()[0]
    assert card['category']=='approval' and card['payload']['action']=='call_task'
    assert card['state']=='queued'


def test_budget_stop_and_digest(service,monkeypatch):
    sdk=SDK(response())
    service.drafter=ClaudeApiDrafter(client=sdk)
    monkeypatch.setenv('CLOSER_LLM_DAILY_USD_MAX','0')
    service.draft_tick()
    assert not sdk.calls
    assert service.close_list()['llm']['budget_reached']
    from customers.deal_closer import DealCloserService
    assert 'daily LLM budget reached' in DealCloserService(service.customers,service.clock).summary()['content']
    monkeypatch.setenv('CLOSER_LLM_DAILY_USD_MAX','5')
    service.draft_tick()
    u=service.rows('SELECT * FROM closer_llm_usage')[0]
    assert u['request_id']=='req_fake' and u['cache_creation_tokens']==30
    assert u['estimated_usd']==pytest.approx(((100+20+30*1.25)*4+50*20)/1e6)
    monkeypatch.setenv('CLOSER_LLM_DAILY_USD_MAX',str(u['estimated_usd']))
    assert service.llm_health()['budget_reached']
    service.clock=lambda:datetime(2026,12,9,12,tzinfo=timezone.utc)
    assert not service.llm_health()['budget_reached']


def test_only_changed_or_new_dwell_breach(service,monkeypatch):
    sdk=SDK(response(),response(),response())
    service.drafter=ClaudeApiDrafter(client=sdk)
    service.repo.update('customer_enquiries',1,stage='qualified',stage_entered_at=service.clock().isoformat())
    service.draft_tick()
    service.draft_tick()
    assert len(sdk.calls)==1
    assert json.loads(sdk.calls[0]['messages'][0]['content'])['as_of']==service.clock().isoformat()
    service.clock=lambda:datetime(2026,12,8,13,tzinfo=timezone.utc)
    service.draft_tick()
    assert len(sdk.calls)==1  # Advancing context time alone must not spend another call.
    service.clock=lambda:datetime(2026,12,9,13,tzinfo=timezone.utc)
    service.draft_tick()
    service.draft_tick()
    assert len(sdk.calls)==2
    service.customers.log(1,'email_in','Here are my drawings',occurred_at=service.clock().isoformat())
    service.draft_tick()
    service.draft_tick()
    assert len(sdk.calls)==3
    c=service.customers.create_customer(name='Second',email='second@example.test')
    service.customers.create_enquiry(c['id'],title='Wardrobe')
    monkeypatch.setenv('CLOSER_LLM_MAX_DEALS_PER_TICK','0')
    assert not service.draft_selection()


@pytest.mark.parametrize('status',[429,500,503,400,401])
def test_api_error_leaves_queued(service,status):
    request=httpx.Request('POST','https://example.test/messages')
    r=httpx.Response(status,request=request)
    error=anthropic.RateLimitError('fake',response=r,body={}) if status==429 else anthropic.APIStatusError('fake',response=r,body={})
    sdk=SDK(error,response())
    service.drafter=ClaudeApiDrafter(client=sdk)
    service.tick()
    assert not service.approvals()
    assert not service.rows('SELECT * FROM closer_draft_history')
    assert service.draft_selection()
    assert bool(service.llm_health()['alert']) == (400<=status<429)
    service.draft_tick()
    assert len(sdk.calls)==2


def test_connection_error_retry_next_tick(service):
    sdk=SDK(anthropic.APIConnectionError(request=httpx.Request('POST','https://example.test')))
    service.drafter=ClaudeApiDrafter(client=sdk)
    service.draft_tick()
    assert service.draft_selection() and not service.approvals()


def test_ratecard_upload_auth_parse_cache(service):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.auth as auth
    from api.closer_v2 import router,get_service
    from customers.closer_ratecards import Ratecards
    from openpyxl import Workbook
    from unittest.mock import patch
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[get_service]=lambda:service
    book=Workbook();book.active.append(['Customer-safe kitchen guide GBP',1000,2000])
    data=io.BytesIO();book.save(data)
    with patch.object(auth,'API_ACCESS_TOKEN','test'),TestClient(app) as client:
        assert client.get('/deal-closer/ratecards').status_code==401
        assert client.post('/deal-closer/ratecards',files={'file':('guide.xlsx',data.getvalue())}).status_code==401
        headers={'Authorization':'Bearer test'}
        r=client.post('/deal-closer/ratecards',headers=headers,files={'file':('../guide.xlsx',data.getvalue())})
        assert r.status_code==200 and r.json()['name']=='guide.xlsx'
        assert r.json()['size']==len(data.getvalue()) and r.json()['parsed_at']
        assert len(client.get('/deal-closer/ratecards',headers=headers).json())==1
        assert client.post('/deal-closer/ratecards',headers=headers,files={'file':('bad.exe',b'bad')}).status_code==400
    store=Ratecards(service.repo.db_path)
    assert store.root.parent==service.repo.db_path.parent
    assert '1000' in store.summaries()[0]['summary']
    sdk=SDK(response())
    service.drafter=ClaudeApiDrafter(client=sdk)
    service.draft_tick()
    assert 'Customer-safe kitchen guide' in sdk.calls[0]['system'][0]['text']
    assert get_schema_version(service.repo.db_path)==58
    initialise_schema(service.repo.db_path)


def test_migration_from_56_preserves_enquiries(service):
    with connection_scope(service.repo.db_path) as c:
        for table in ('closer_llm_usage','closer_draft_history','closer_ratecards'):
            c.execute('DROP TABLE '+table)
        c.execute('DELETE FROM schema_migrations WHERE version>=57')
    assert get_schema_version(service.repo.db_path)==56
    initialise_schema(service.repo.db_path)
    initialise_schema(service.repo.db_path)
    assert get_schema_version(service.repo.db_path)==58
    assert service.repo.get('customer_enquiries',1)['title']=='Kitchen'
    assert service.rows('SELECT * FROM closer_llm_usage')==[]


def test_context_changed_during_call_never_submits(service):
    class Changed:
        def draft(self,pack):
            service.customers.log(1,'email_in','Updated scope',occurred_at=service.clock().isoformat())
            return Move.model_validate(move())
    service.drafter=Changed()
    service.draft_tick()
    assert not service.rows('SELECT * FROM closer_draft_history')
    assert not service.approvals() and service.draft_selection()


def test_max_deals_and_repeated_dwell(service,monkeypatch):
    c=service.customers.create_customer(name='Second',email='second@example.test')
    service.customers.create_enquiry(c['id'],title='Wardrobe')
    monkeypatch.setenv('CLOSER_LLM_MAX_DEALS_PER_TICK','1')
    assert len(service.draft_selection())==1
    sdk=SDK(response(),response())
    service.drafter=ClaudeApiDrafter(client=sdk)
    service.repo.update('customer_enquiries',1,stage='qualified',stage_entered_at='2026-12-01T12:00:00Z')
    service.draft_tick()
    assert len(sdk.calls)==1
    # Skip the second deal to test another dwell interval on the first.
    service.repo.update('customer_enquiries',2,status='paused')
    service.draft_tick()
    assert len(sdk.calls)==1
    service.clock=lambda:datetime(2026,12,9,13,tzinfo=timezone.utc)
    service.draft_tick()
    assert len(sdk.calls)==2


def test_cloud_email_autosend_uses_existing_guardrails(service,monkeypatch):
    from customers.mailboxes import Mailbox
    class Mail:
        calls=[]
        def fetch_sent(self,*args): return []
        def send(self,payload): self.calls.append(payload); return 'fake:1'
    box=Mail()
    service.email_box=Mailbox('sai@ikeng.online',box,box)
    data=dict(move(),action='message',channel='email',to='test@example.test',
              text='Would you like to arrange a call to discuss your project?',reason='Call booking')
    service.drafter=ClaudeApiDrafter(client=SDK(response(data)))
    monkeypatch.setenv('EMAIL_SEND_ENABLED','true')
    service.tick()
    assert len(box.calls)==1
    assert service.rows('SELECT state FROM closer_outbox')[0]['state']=='sent'


def test_worker_keeps_drafting_and_digest_when_suggestions_fail(service,monkeypatch):
    from customers.deal_closer import DealCloserService
    drafts=[]
    digests=[]
    worker=DealCloserService(service.customers,service.clock,NS(send=lambda payload:digests.append(payload)))
    def broken():
        raise RuntimeError('Fake suggestion failure')
    monkeypatch.setattr(worker,'suggest',broken)
    monkeypatch.setattr(CloserV2Service,'tick',lambda self:drafts.append(True))
    result=worker.tick()
    assert drafts==[True] and len(digests)==1
    assert 'RuntimeError' in result['errors']
