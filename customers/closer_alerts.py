"""Private, durable owner alerts; provider outcomes are never retried automatically."""
import os
import re
from datetime import datetime, timezone, timedelta
from storage.database import connection_scope
from customers.closer_guardrails import dt, enabled


def private(value):
    text=re.sub(r'[^\s@]+@[^\s@]+', '[email]', str(value or ''))
    return re.sub(r'\+?\d[\d\s().-]{6,}\d', '[phone]', text)


def _fresh(value,cutoff):
    try: return dt(value)>=cutoff
    except (TypeError,ValueError): return False


class CloserAlerts:
    def __init__(self, repo, clock=None, sender=None):
        self.repo=repo
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.sender=sender

    def record(self,key,deal_id,event,channel='',snippet='',reasons=()):
        first='Owner'; reference='Desk'
        if deal_id:
            e=self.repo.get('customer_enquiries',deal_id)
            name=self.repo.get('customers',e['customer_id'])['name']
            first=private(name).split()[0] if name else 'Customer'
            reference=e['reference']
        content=f'{first} ({reference}) | {channel} | {event}\n{private(snippet)[:140]}'
        if reasons: content+='\n'+private('; '.join(reasons))[:300]
        content+='\n'+(os.getenv('CLOSER_APP_URL') or '').rstrip('/')+'#approve'
        with self.repo._scope() as c:
            c.execute('INSERT OR IGNORE INTO closer_alerts(event_key,deal_id,event,content,created_at) VALUES (?,?,?,?,?)',
                      (key,deal_id,event,content,self.clock().isoformat()))

    def list(self,since=None):
        with self.repo._scope() as c:
            return list(reversed([dict(x) for x in c.execute('SELECT id,deal_id,event,content,created_at FROM closer_alerts WHERE created_at>? ORDER BY id DESC LIMIT 200',(since or '',))]))

    def collect(self):
        with self.repo._scope() as c:
            inbound=[dict(x) for x in c.execute("SELECT * FROM customer_activities WHERE kind IN ('email_in','whatsapp_in','form_in') AND NOT EXISTS (SELECT 1 FROM closer_alerts WHERE event_key='in:'||customer_activities.id)")]
            moves=[dict(x) for x in c.execute("SELECT * FROM closer_outbox WHERE category='approval' OR state='sent'")]
        import json
        # Only fresh events alert: history (including events recorded while alerts were
        # off or before this feature existed) must never replay as a flood.
        cutoff=self.clock()-timedelta(hours=2)
        inbound=[a for a in inbound if _fresh(a.get('occurred_at') or a.get('created_at'),cutoff)]
        moves=[m for m in moves if _fresh(m.get('created_at'),cutoff)]
        for a in inbound: self.record('in:'+str(a['id']),a['enquiry_id'],'customer_replied',a['kind'].split('_')[0],a['summary'])
        for m in moves:
            event='auto_sent' if m['state']=='sent' and m['category']=='routine' else 'needs_approval'
            if event=='needs_approval' and m['category']!='approval': continue
            policy=json.loads(m['guardrail_result'])
            self.record(event+':'+str(m['id']),m['deal_id'],event,m['channel'],json.loads(m['payload'])['text'],policy['approval']+policy['blocked'])

    def flush(self):
        if not enabled('ALERTS_ENABLED') or not os.getenv('CLOSER_ALERT_EMAIL'): return
        now=self.clock()
        with connection_scope(self.repo.db_path) as c:
            c.execute('BEGIN IMMEDIATE')
            rows=[dict(x) for x in c.execute('SELECT * FROM closer_alerts WHERE attempted_at IS NULL ORDER BY id')]
            stale=[r for r in rows if not _fresh(r['created_at'],now-timedelta(hours=2))]
            for r in stale: c.execute("UPDATE closer_alerts SET attempted_at=?,error='stale' WHERE id=?",(now.isoformat(),r['id']))
            rows=[r for r in rows if r not in stale]
            used=sum(dt(x[0])>now-timedelta(hours=1) for x in c.execute('SELECT attempted_at FROM closer_alerts WHERE attempted_at IS NOT NULL GROUP BY deal_id,attempted_at'))
            groups={}
            for r in rows: groups.setdefault(r['deal_id'],[]).append(r)
            batches=[]
            for group in groups.values():
                if used>=int(os.getenv('CLOSER_ALERT_MAX_PER_HOUR') or '20'): break
                if dt(group[-1]['created_at'])>now-timedelta(seconds=60): continue
                ids=[r['id'] for r in group]
                for ident in ids: c.execute('UPDATE closer_alerts SET attempted_at=? WHERE id=?',(now.isoformat(),ident))
                batches.append(group);used+=1
        for group in batches:
            try:
                sender=self.sender
                if sender is None:
                    from customers.mailboxes import customer_mailbox
                    sender=customer_mailbox().sender
                sender.send({'recipient':os.environ['CLOSER_ALERT_EMAIL'],'subject':'[IK closer] '+group[-1]['content'].splitlines()[0], 'body':'\n\n'.join(r['content'] for r in group)})
                with connection_scope(self.repo.db_path) as c:
                    for r in group: c.execute('UPDATE closer_alerts SET sent_at=? WHERE id=?',(now.isoformat(),r['id']))
            except Exception as exc:
                with connection_scope(self.repo.db_path) as c:
                    for r in group: c.execute('UPDATE closer_alerts SET error=? WHERE id=?',(type(exc).__name__,r['id']))
