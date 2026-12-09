"""One process-wide coordinator shared by scheduled and webhook runs."""
import threading
import time
from datetime import timedelta
from customers.closer_alerts import CloserAlerts
from customers.closer_guardrails import dt


class RunCoordinator:
    def __init__(self, monotonic=time.monotonic):
        self.lock=threading.Lock(); self.running=False; self.again=False
        self.last_kick=None; self.monotonic=monotonic

    def _run_claimed(self, work, followup=None):
        try:
            current=work
            while True:
                try:
                    current()
                except Exception:
                    with self.lock:
                        pending=self.again
                        self.again=False
                    if not pending: raise
                    current=followup or work
                    continue
                with self.lock:
                    if not self.again:
                        self.running=False
                        return True
                    self.again=False
                current=followup or work
        except BaseException:
            with self.lock: self.running=False
            raise

    def execute(self, work, followup=None):
        with self.lock:
            if self.running:
                self.again=True
                return False
            self.running=True
        return self._run_claimed(work,followup)

    def kick(self,work):
        with self.lock:
            now=self.monotonic()
            if self.running:
                self.again=True
                return 'pending'
            if self.last_kick is not None and now-self.last_kick<20: return 'debounced'
            self.last_kick=now
            self.running=True
        def background():
            try: self._run_claimed(work)
            except Exception:
                import logging
                logging.getLogger(__name__).warning('Closer kick failed')
        threading.Thread(target=background,daemon=True).start()
        return 'accepted'


coordinator=RunCoordinator()


class FastCloserService:
    def __init__(self, customers, clock, closer=None, alerts=None):
        from customers.closer_v2 import CloserV2Service
        self.customers=customers;self.repo=customers.repo;self.clock=clock
        self.closer=closer or CloserV2Service(customers,clock)
        self.alerts=alerts or CloserAlerts(self.repo,clock)

    def run(self):
        self.customers.poll_inbox(since_days=1,limit=30)
        rows=self.closer.rows("SELECT * FROM customer_activities WHERE kind IN ('email_in','whatsapp_in','form_in') AND id NOT IN (SELECT activity_id FROM closer_fast_inbound)")
        cutoff=self.clock()-timedelta(days=1)
        def fresh(a):
            try: return dt(a['occurred_at'])>=cutoff
            except (TypeError,ValueError): return False
        rows=[a for a in rows if fresh(a)]
        ids={x['enquiry_id'] for x in rows}
        if ids:
            self.closer.draft_tick(deal_ids=ids)
            # Mark only contexts with a drafting history or unresolved move. Errors stay eligible.
            for a in rows:
                if self.closer.rows('SELECT 1 FROM closer_draft_history WHERE deal_id=? AND context_key=?',(a['enquiry_id'],self.closer.context_key(a['enquiry_id']))):
                    with self.repo._scope() as c:
                        c.execute('INSERT OR IGNORE INTO closer_fast_inbound VALUES (?,?)',(a['id'],self.clock().isoformat()))
        self.closer.send_tick()
        self.alerts.collect()
        self.check_offline()
        self.alerts.flush()

    def heartbeat(self,status,error=''):
        self.closer.llm_state('desk_heartbeat',{'last_seen_at':self.clock().isoformat(),'status':status,'error':error[:200]})
        return {'status':'recorded'}

    def check_offline(self):
        import json
        rows=self.closer.rows("SELECT value FROM deal_closer_state WHERE key='desk_heartbeat'")
        if not rows:
            self.heartbeat('starting')
            return
        beat=json.loads(rows[0]['value'])
        if self.clock()-dt(beat['last_seen_at'])>timedelta(minutes=10):
            self.alerts.record('offline:'+beat['last_seen_at'],None,'watcher_offline','whatsapp','WhatsApp watcher offline > 10 min')
