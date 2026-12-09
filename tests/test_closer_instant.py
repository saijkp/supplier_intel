from datetime import datetime, timezone, timedelta
from customers.closer_alerts import CloserAlerts, private
from customers.closer_instant import RunCoordinator
from tests.test_closer_v2 import deal, message, move
import pytest
from uuid import uuid4
from pathlib import Path
from storage.database import initialise_schema
from storage.customer_repository import CustomerRepository
from customers.customer_service import CustomerService
from customers.closer_v2 import CloserV2Service

@pytest.fixture
def service():
    path=Path('instant-test-'+uuid4().hex+'.sqlite')
    initialise_schema(path)
    s=CloserV2Service(CustomerService(CustomerRepository(path),mailboxes={}),lambda:datetime(2026,12,8,12,tzinfo=timezone.utc))
    yield s
    path.unlink(missing_ok=True)



def test_alert_disabled_private_idempotent(service,monkeypatch):
    monkeypatch.delenv('ALERTS_ENABLED',raising=False)
    e=deal(service)
    class Sender:
        def send(self,p): raise AssertionError('disabled')
    a=CloserAlerts(service.repo,service.clock,Sender())
    for _ in range(2): a.record('one',e['id'],'customer_replied','email','Call +44 7700 900123 or jo@example.com')
    a.flush()
    rows=a.list();assert len(rows)==1
    assert '900123' not in rows[0]['content'] and '@' not in rows[0]['content']


def test_coalesce_cap(service,monkeypatch):
    monkeypatch.setenv('ALERTS_ENABLED','true');monkeypatch.setenv('CLOSER_ALERT_EMAIL','owner@example.com');monkeypatch.setenv('CLOSER_ALERT_MAX_PER_HOUR','1')
    sent=[]
    class Sender:
        def send(self,p): sent.append(p)
    a=CloserAlerts(service.repo,service.clock,Sender());e=deal(service)
    a.record('a',e['id'],'customer_replied');a.record('b',e['id'],'needs_approval')
    a.clock=lambda:service.clock()+timedelta(seconds=61)
    a.flush();a.flush();assert len(sent)==1
    a.record('c',e['id'],'customer_replied');a.clock=lambda:service.clock()+timedelta(seconds=122)
    a.flush();assert len(sent)==1


def test_coordinator_debounce_and_run_again():
    now=[100];r=RunCoordinator(lambda:now[0]);calls=[]
    def work():
        calls.append(1)
        if len(calls)==1: assert r.execute(work) is False
    assert r.execute(work);assert len(calls)==2
    r.last_kick=100;assert r.kick(work)=='debounced'


def test_desk_defaults_off_and_inbound_first(service,monkeypatch):
    e=deal(service,source='form');service.submit(move(e))
    assert service.desk_outbox()==[]
    monkeypatch.setenv('CLOSER_DESK_SEND_ENABLED','true')
    assert service.desk_outbox()==[]
    service.ingest({'messages':[message()]})
    # Context change invalidates the original draft.
    service.desk_outbox();service.submit(move(e))
    items=service.desk_outbox();assert len(items)==1 and items[0]['last_inbound_at']


def test_offline_alert(service):
    from customers.closer_instant import FastCloserService
    f=FastCloserService(service.customers,service.clock,closer=service)
    f.heartbeat('watching');f.clock=lambda:service.clock()+timedelta(minutes=11)
    f.check_offline();assert any(x['event']=='watcher_offline' for x in f.alerts.list())


def test_fast_only_new_deals(service):
    from customers.closer_instant import FastCloserService
    e=deal(service);other=deal(service,'+447700900999')
    service.customers.log(e['id'],'email_in','Hello')
    service.customers.poll_inbox=lambda **kw: {}
    drafted=[]
    def draft(deal_ids=None):
        drafted.append(deal_ids)
        with service.repo._scope() as c:
            for ident in deal_ids:
                c.execute('INSERT INTO closer_draft_history VALUES (?,?,?,?)',(ident,service.context_key(ident),0,service.clock().isoformat()))
    service.draft_tick=draft
    service.send_tick=lambda:None
    f=FastCloserService(service.customers,service.clock,closer=service)
    f.run();assert drafted==[{e['id']}]
    assert other['id'] not in drafted[0]
    f.run();assert len(drafted)==1


def test_kick_during_run_coalesces_once():
    import threading
    r=RunCoordinator();entered=threading.Event();release=threading.Event();calls=[]
    def work():
        calls.append(1)
        if len(calls)==1: entered.set();assert release.wait(3)
    thread=threading.Thread(target=r.execute,args=(work,));thread.start()
    assert entered.wait(3)
    for _ in range(5): assert r.kick(work)=='pending'
    release.set();thread.join(3)
    assert calls==[1,1] and not r.running


def test_hard_desk_cap_even_when_config_raised(service,monkeypatch):
    from storage.database import connection_scope
    import json
    monkeypatch.setenv('CLOSER_DESK_SEND_ENABLED','true');monkeypatch.setenv('CLOSER_DESK_WA_MAX_PER_HOUR','999')
    e=deal(service);service.ingest({'messages':[message()]});service.submit(move(e))
    with connection_scope(service.repo.db_path) as c:
        for n in range(15):
            c.execute("INSERT INTO closer_outbox(move_key,deal_id,channel,payload,category,guardrail_result,state,created_at,attempted_at) VALUES (?,?,'chrome',?,'routine','{}','failed',?,?)",('fake-'+str(n),e['id'],json.dumps(move(e)),service.clock().isoformat(),service.clock().isoformat()))
    assert service.desk_outbox()==[]


def test_history_never_replays_as_alerts_or_fast_drafts(service,monkeypatch):
    """First deploy: old inbound messages and old queued approvals must not flood the owner or the drafter."""
    from customers.closer_instant import FastCloserService
    monkeypatch.setenv('ALERTS_ENABLED','true');monkeypatch.setenv('CLOSER_ALERT_EMAIL','owner@example.com')
    e=deal(service)
    service.customers.log(e['id'],'email_in','Old hello',occurred_at='2026-11-20T10:00:00+00:00')
    sent=[]
    class Sender:
        def send(self,p): sent.append(p)
    a=CloserAlerts(service.repo,service.clock,Sender())
    a.collect();assert a.list()==[]
    a.record('old',e['id'],'customer_replied')
    a.clock=lambda:service.clock()+timedelta(hours=3)
    a.flush();assert sent==[]
    service.customers.poll_inbox=lambda **kw: {}
    drafted=[]
    service.draft_tick=lambda deal_ids=None: drafted.append(deal_ids)
    service.send_tick=lambda:None
    FastCloserService(service.customers,service.clock,closer=service,alerts=a).run()
    assert drafted==[]
