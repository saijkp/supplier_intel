"""Durable deal closer orchestration. All external effects are injectable."""
import hashlib
import json
import os
import re
import logging
import threading
from datetime import datetime, timedelta, timezone
from storage.database import connection_scope
from customers.customer_service import CustomerService
from storage.customer_repository import CustomerRepository
from customers.closer_drafter import Move
from customers.closer_guardrails import GuardrailChecker, STAGES, UK, dt, working_hours, enabled, is_chaser, quiet
from customers.closer_contacts import phone

_draft_lock = threading.Lock()
logger = logging.getLogger(__name__)

class CloserV2Service:
    def __init__(self,customers=None,clock=None,email_box=None,guardrails=None,drafter=None):
        self.customers=customers if customers is not None else CustomerService()
        self.repo=self.customers.repo
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.email_box=email_box
        self.guardrails=guardrails or GuardrailChecker()
        self.drafter=drafter

    def rows(self,sql,args=()):
        with connection_scope(self.repo.db_path) as c: return [dict(r) for r in c.execute(sql,args).fetchall()]

    def ingest(self,payload):
        for message in payload['messages']: self._message(message)
        with connection_scope(self.repo.db_path) as c:
            c.execute("INSERT INTO deal_closer_state(key,value) VALUES ('chrome_last_ingest_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(self.clock().isoformat()),))
        return {'status':'accepted','count':len(payload['messages'])}

    def _message(self,m):
        direction=m['direction']; number=phone(m.get('phone_e164'))
        chat=m['chat_key']; timestamp=dt(m['ts']).isoformat(); text=m['text']
        if dt(timestamp)>self.clock()+timedelta(minutes=5): raise ValueError('Future message timestamp')
        ident=hashlib.sha256(json.dumps([chat,direction,timestamp,text],ensure_ascii=False).encode()).hexdigest()
        with self.repo.transaction() as repo:
            c=repo._connection
            if c.execute('SELECT 1 FROM whatsapp_messages WHERE wamid=?',(ident,)).fetchone(): return
            matches=[x for x in repo.rows('customers') if number and number in {phone(x.get('phone')),phone(x.get('whatsapp'))}]
            suppliers=[dict(x) for x in c.execute('SELECT * FROM supplier_contacts WHERE phone_e164=? OR chat_id=?',(number,chat)).fetchall()]
            deal=None; supplier_id=None
            service=CustomerService(repo,mailboxes={})
            # Multiple exact contact matches or multiple active deals need explicit triage.
            if len(matches)==1:
                deals=repo.rows('customer_enquiries',"customer_id=? AND status NOT IN ('won','lost','closed')",(matches[0]['id'],))
                if len(deals)==1: deal=deals[0]
            elif not matches and len(suppliers)==1:
                supplier_id=suppliers[0]['supplier_id']
            if not matches and not suppliers and direction=='in' and not number:
                c.execute('INSERT OR IGNORE INTO closer_triage(contact,first_text,created_at) VALUES (?,?,?)',(chat,text,timestamp))
            if not matches and not suppliers and direction=='in' and number:
                customer=service.create_customer(name='WhatsApp '+(number or chat),phone=number or '',source='WhatsApp')
                deal=service.create_enquiry(customer['id'],title='WhatsApp enquiry',next_action='Identify customer and reply; offer a call')
                c.execute('INSERT OR IGNORE INTO closer_triage(contact,first_text,created_at,customer_id) VALUES (?,?,?,?)',
                    (number or chat,text,timestamp,customer['id']))
            elif matches and not deal:
                c.execute('INSERT OR IGNORE INTO closer_triage(contact,first_text,created_at,customer_id) VALUES (?,?,?,?)',
                    (number or chat,text,timestamp,matches[0]['id']))
            c.execute('INSERT INTO whatsapp_messages(wamid,phone_e164,direction,source,ts,type,text,media_id,filename,mime,raw_json,deal_id,supplier_id,chat_id,processed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (ident,number,direction,'chrome',timestamp,'text',text,None,None,None,json.dumps(m),deal['id'] if deal else None,supplier_id,chat,self.clock().isoformat()))
            c.execute('UPDATE whatsapp_messages SET attachment_names=?,chat_name=? WHERE wamid=?',(json.dumps(m.get('attachment_names',[])),m.get('chat_name',''),ident))
            if deal:
                service.log(deal['id'],'whatsapp_'+direction,text or '[WhatsApp '+str('message')+']',occurred_at=timestamp,external_id='wa:'+ident)
                if direction=='in' and re.search(r'\b(stop|not interested|unsubscribe)\b',text,re.I):
                    repo.update('customer_enquiries',deal['id'],contact_stopped_at=timestamp)

    def ledger(self,deal_id):
        e=self.customers.get_enquiry(deal_id)
        items=self.timeline(deal_id)
        inbound={}; outbound={}
        for item in items:
            channel=item['channel']; direction=item['direction']
            if channel in {'whatsapp','email','call','indeed'} and direction in {'in','out'}:
                target=inbound if direction=='in' else outbound
                if channel not in target or dt(item['ts'])>dt(target[channel]): target[channel]=item['ts']
        for channel in {'whatsapp','email','call','indeed'}:
            e['last_in_at_'+channel]=inbound.get(channel);e['last_out_at_'+channel]=outbound.get(channel)
        last_in=max((dt(x) for x in inbound.values()),default=None)
        last_out=max((dt(x) for x in outbound.values()),default=None)
        e['they_wrote_last']=bool(last_in and (not last_out or last_in>last_out))
        values={k:v for k,v in e.items() if k.startswith(('last_in_at_','last_out_at_'))}
        self.repo.update('customer_enquiries',deal_id,**values,they_wrote_last=int(e['they_wrote_last']))
        return e

    def timeline(self,deal_id):
        self.repo.get('customer_enquiries',deal_id)
        items=[]
        for a in self.repo.rows('customer_activities','enquiry_id=?',(deal_id,)):
            parts=a['kind'].rsplit('_',1)
            items.append({'id':'activity:'+str(a['id']),'ts':a['occurred_at'],'channel':parts[0],
                'direction':parts[1] if len(parts)>1 else '', 'text':a['summary']})
        # WhatsApp activities are the canonical log; raw media details remain linked by wamid.
        return sorted(items,key=lambda x:(dt(x['ts']),x['id']))

    def queue(self,include_pending=False,draft_candidates=False):
        result=[]; now=self.clock()
        for row in self.repo.rows('customer_enquiries'):
            if row['status'] in {'lost','closed','paused','nurture','not responding'} or row['stage'] in {'lost','nurture'} or row.get('contact_stopped_at'): continue
            if row['stage']=='won' and row.get('closer_reviewed_at'): continue
            e=self.ledger(row['id'])
            timeline=self.timeline(e['id'])
            last_in=max((dt(x['ts']) for x in timeline if x['direction']=='in'),default=None)
            urgent=bool(e['they_wrote_last'] and last_in and working_hours(last_in,now)>=2)
            limit,goal=STAGES.get(e['stage'],STAGES['new'])
            entered=e.get('stage_entered_at') or e['created_at']
            elapsed=working_hours(entered,now) if e['stage'] in {'new','proposal','decision'} else (now-dt(entered)).total_seconds()/3600
            due=e.get('next_action_due') and dt(e['next_action_due'])<=now
            pending=self.rows("SELECT id FROM closer_outbox WHERE deal_id=? AND state IN ('queued','approved','ready_for_desk','sending','ambiguous')",(e['id'],))
            if (draft_candidates or urgent or e['stage']=='won' or elapsed>=limit or due) and (include_pending or not pending):
                result.append({'as_of':now.isoformat(),'ledger':{k:v for k,v in e.items() if k not in {'activities','messages','quotes'}},
                    'timeline':timeline[-30:],'playbook':{'stage':e['stage'],'goal':goal,'dwell_hours':limit},
                    'deadline_hook':e.get('deadline_hook'),'open_promises':self.repo.rows('customer_promises',"enquiry_id=? AND status='open'",(e['id'],)),
                    'customer_quotes':e.get('quotes',[]),
                    'urgent':urgent})
        return sorted(result,key=lambda p:(not p['urgent'],-float(p['ledger'].get('est_value_gbp') or 0)))

    def gaps(self):
        now=self.clock()
        return [{'deal_id':e['id'],'reference':e['reference'],'last_wa_at':last} for e in self.repo.rows('customer_enquiries')
            if e['status'] not in {'won','lost','closed','paused','nurture','not responding'}
            for last in [next(iter(self.rows('SELECT max(ts) AS ts FROM whatsapp_messages WHERE deal_id=?',(e['id'],))))['ts']]
            if now-dt(last or e['created_at'])>=timedelta(hours=48)]

    def _policy(self,move):
        e=self.ledger(move['deal_id']); customer=e['customer']
        def amounts(value): return re.findall(r'£\s*[\d,]+(?:\.\d{2})?',str(value))
        e['own_amounts']=amounts(json.dumps(e,default=str,ensure_ascii=False))
        foreign=[]
        for other in self.repo.rows('customer_enquiries','id!=?',(e['id'],)):
            content=json.dumps(self.customers.get_enquiry(other['id']),default=str,ensure_ascii=False)
            foreign.append({'reference':other['reference'],'amounts':amounts(content)})
        last_in=max((x['ts'] for x in self.timeline(e['id']) if x['direction']=='in'),default='1970-01-01T00:00:00+00:00',key=dt)
        chasers=[x['sent_at'] for x in self.rows("SELECT sent_at FROM closer_outbox WHERE deal_id=? AND chaser=1 AND state='sent'",(e['id'],)) if dt(x['sent_at'])>dt(last_in)]
        today=self.clock().astimezone(UK).date()
        daily=sum(dt(x['attempted_at']).astimezone(UK).date()==today for x in self.rows('SELECT attempted_at FROM closer_outbox WHERE attempted_at IS NOT NULL'))
        return self.guardrails.check(move,e,customer,suppliers=self.rows('SELECT * FROM supplier_contacts'),foreign=foreign,now=self.clock(),chasers=chasers,daily=daily)

    def submit(self,data):
        move=Move.model_validate(data).model_dump()
        if move['action']=='none':
            if self.repo.get('customer_enquiries',move['deal_id'])['stage']=='won':
                self.repo.update('customer_enquiries',move['deal_id'],closer_reviewed_at=self.clock().isoformat())
            return {'state':'none'}
        policy=self._policy(move)
        context_key=self.context_key(move['deal_id'])
        key=hashlib.sha256((json.dumps(move,sort_keys=True)+context_key).encode()).hexdigest()
        category='approval' if policy['approval'] or policy['blocked'] or move['action'] in {'stage_change','call_task'} else move['category']
        with connection_scope(self.repo.db_path) as c:
            c.execute('BEGIN IMMEDIATE')
            existing=c.execute('SELECT id,state FROM closer_outbox WHERE move_key=?',(key,)).fetchone()
            if existing: return dict(existing)
            if c.execute("SELECT 1 FROM closer_outbox WHERE deal_id=? AND state IN ('queued','approved','ready_for_desk','sending','ambiguous')",(move['deal_id'],)).fetchone():
                raise ValueError('Deal already has an unresolved move')
            cursor=c.execute('INSERT INTO closer_outbox(move_key,deal_id,channel,payload,category,guardrail_result,state,created_at,chaser,context_key) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (key,move['deal_id'],move['channel'],json.dumps(move),category,json.dumps(policy),'queued',self.clock().isoformat(),int(is_chaser(move)),context_key))
            c.execute("UPDATE customer_enquiries SET closer_reviewed_at=? WHERE id=? AND stage='won'",(self.clock().isoformat(),move['deal_id']))
            if category=='approval':
                from customers.closer_alerts import CloserAlerts
                CloserAlerts(CustomerRepository(self.repo.db_path,connection=c),self.clock).record(
                    'needs_approval:'+str(cursor.lastrowid),move['deal_id'],'needs_approval',move['channel'],move['text'],policy['approval']+policy['blocked'])
            return {'id':cursor.lastrowid,'state':'queued','category':category,'guardrails':policy}

    def context_key(self,deal_id):
        e=self.repo.get('customer_enquiries',deal_id)
        customer=self.repo.get('customers',e['customer_id'])
        stable={k:v for k,v in e.items() if k not in {'updated_at','closer_reviewed_at','they_wrote_last'} and not k.startswith(('last_in_at_','last_out_at_'))}
        return hashlib.sha256(json.dumps({'timeline':self.timeline(deal_id),'enquiry':stable,
            'customer':customer,'quotes':self.customers.get_enquiry(deal_id).get('quotes',[]),
            'promises':self.repo.rows('customer_promises',"enquiry_id=? AND status='open'",(deal_id,))},sort_keys=True,default=str).encode()).hexdigest()

    def approvals(self):
        result=self.rows("SELECT * FROM closer_outbox WHERE state IN ('queued','approved','sending','failed','ambiguous') ORDER BY id")
        for row in result:
            row['payload']=json.loads(row['payload']);row['guardrail_result']=json.loads(row['guardrail_result'])
        return result

    def approve(self,move_id,decision='approve',text=None):
        if decision not in {'approve','reject','edit'}: raise ValueError('Invalid decision')
        row=next(iter(self.rows('SELECT * FROM closer_outbox WHERE id=?',(move_id,))),None)
        if not row or row['state'] not in {'queued','approved'}: raise ValueError('Move cannot be edited or approved')
        move=json.loads(row['payload'])
        if text is not None: move['text']=text;Move.model_validate(move)
        policy=self._policy(move)
        if decision=='approve' and policy['blocked']: raise ValueError('; '.join(policy['blocked']))
        state={'approve':'approved','reject':'rejected','edit':'queued'}[decision]
        with connection_scope(self.repo.db_path) as c:
            c.execute("UPDATE closer_outbox SET payload=?,guardrail_result=?,state=?,approved_at=? WHERE id=? AND state IN ('queued','approved')",
                (json.dumps(move),json.dumps(policy),state,self.clock().isoformat() if decision=='approve' else None,move_id))
        return {'id':move_id,'state':state}

    def bulk(self,command):
        decisions=parse_bulk(command)
        # Validate all IDs before mutating any row.
        available={x['id']:x for x in self.approvals() if x['state'] in {'queued','approved'}}
        for ident,decision in decisions:
            if ident not in available: raise ValueError('Unknown approval card')
            if decision=='approve' and self._policy(available[ident]['payload'])['blocked']: raise ValueError('Blocked card cannot be approved')
        return [self.approve(ident,decision) for ident,decision in decisions]

    def send_tick(self):
        for row in self.rows("SELECT * FROM closer_outbox WHERE state IN ('queued','approved') ORDER BY id"):
            if row['context_key']!=self.context_key(row['deal_id']):
                with connection_scope(self.repo.db_path) as c:
                    c.execute("UPDATE closer_outbox SET state='rejected',error='Context changed; draft again' WHERE id=? AND state IN ('queued','approved')",(row['id'],))
                continue
            move=json.loads(row['payload']); policy=self._policy(move)
            with connection_scope(self.repo.db_path) as c:
                c.execute('UPDATE closer_outbox SET guardrail_result=? WHERE id=?',(json.dumps(policy),row['id']))
            if policy['blocked'] or policy['defer']: continue
            if row['state']!='approved' and (row['category']!='routine' or policy['approval']): continue
            if move['action'] in {'call_task','stage_change'}:
                if row['state']=='approved':
                    if move['action']=='stage_change':
                        self.repo.update('customer_enquiries',row['deal_id'],stage=move['text'],stage_entered_at=self.clock().isoformat(),next_action=STAGES.get(move['text'],(0,'Review nurture'))[1],next_action_due=self.clock().date().isoformat())
                    else:
                        self.repo.update('customer_enquiries',row['deal_id'],next_action=move['text'],next_action_due=self.clock().date().isoformat())
                    with connection_scope(self.repo.db_path) as c: c.execute("UPDATE closer_outbox SET state='sent',sent_at=? WHERE id=?",(self.clock().isoformat(),row['id']))
                continue
            if row['channel'] not in {'chrome','email'}: continue
            if row['channel']=='chrome':
                with connection_scope(self.repo.db_path) as c:
                    c.execute("UPDATE closer_outbox SET state='ready_for_desk' WHERE id=? AND state IN ('queued','approved')",(row['id'],))
                continue
            if not enabled('EMAIL_SEND_ENABLED'): continue
            # Serial transaction guards concurrent ticks and the global daily cap.
            with connection_scope(self.repo.db_path) as c:
                c.execute('BEGIN IMMEDIATE')
                used=c.execute("SELECT attempted_at FROM closer_outbox WHERE attempted_at IS NOT NULL").fetchall()
                count=sum(dt(x[0]).astimezone(UK).date()==self.clock().astimezone(UK).date() for x in used)
                if count>=int(os.getenv('CLOSER_DAILY_AUTOSEND_MAX') or '30'): continue
                # An unresolved send to this deal must be reviewed, never tried again.
                if c.execute("SELECT 1 FROM closer_outbox WHERE deal_id=? AND state IN ('sending','ambiguous')",(row['deal_id'],)).fetchone(): continue
                claimed=c.execute("UPDATE closer_outbox SET state='sending',attempted_at=? WHERE id=? AND state IN ('queued','approved')",(self.clock().isoformat(),row['id'])).rowcount
            if not claimed: continue
            try:
                from customers.mailboxes import customer_mailbox
                from rfq.send_cap import send_with_cap
                box=self.email_box or customer_mailbox()
                if not box: raise ValueError('Customer mailbox unavailable')
                provider_id=send_with_cap(box,{'recipient':move['to'],'subject':'Your IK Eng enquiry','body':move['text']},self.repo.db_path,now=self.clock())
                if not provider_id: raise ValueError('No provider confirmation')
                with self.repo.transaction() as repo:
                    repo._connection.execute("UPDATE closer_outbox SET state='sent',sent_at=?,provider_id=? WHERE id=?",(self.clock().isoformat(),provider_id,row['id']))
                    CustomerService(repo,mailboxes={}).log(row['deal_id'],row['channel']+'_out',move['text'],occurred_at=self.clock().isoformat(),external_id='closer:'+str(row['id']))
            except Exception as exc:
                with connection_scope(self.repo.db_path) as c:
                    c.execute("UPDATE closer_outbox SET state='ambiguous',error=? WHERE id=?",(type(exc).__name__,row['id']))
        self.nurture()

    def desk_health(self):
        heartbeat=self.rows("SELECT value FROM deal_closer_state WHERE key='chrome_last_ingest_at'")
        last=json.loads(heartbeat[0]['value']) if heartbeat else None
        now=self.clock()
        start=dt(last) if last else now.replace(hour=8,minute=0,second=0,microsecond=0)
        return {'last_ingest_at':last,'desk_down':not quiet(now) and working_hours(start,now)>=2}

    def _warm(self,move):
        return any(x['channel']=='whatsapp' and x['direction']=='in' and
                   self.clock()-timedelta(days=30)<=dt(x['ts'])<=self.clock()
                   for x in self.timeline(move['deal_id']))

    def desk_outbox(self):
        if not enabled('CLOSER_DESK_SEND_ENABLED'): return []
        for row in self.rows("SELECT * FROM closer_outbox WHERE state='ready_for_desk'"):
            if row['context_key']!=self.context_key(row['deal_id']):
                with connection_scope(self.repo.db_path) as c:
                    c.execute("UPDATE closer_outbox SET state='rejected',error='Context changed' WHERE id=? AND state='ready_for_desk'",(row['id'],))
        self.send_tick()
        now=self.clock(); result=[]
        if quiet(now): return []
        # Listing reserves capacity permanently until a human reports a result.
        # A lost response must be reconciled, never reissued to another desk.
        eligible=[]
        for row in self.rows("SELECT * FROM closer_outbox WHERE channel='chrome' AND state='ready_for_desk' ORDER BY id"):
            move=json.loads(row['payload']); policy=self._policy(move)
            if not policy['blocked'] and not policy['defer'] and (not policy['approval'] or row['approved_at']) and (row['approved_at'] or row['category']=='routine' and policy['pass']) and self._warm(move) and row['context_key']==self.context_key(row['deal_id']): eligible.append(row)
        with connection_scope(self.repo.db_path) as c:
            c.execute('BEGIN IMMEDIATE')
            attempts=[dt(r[0]) for r in c.execute("SELECT attempted_at FROM closer_outbox WHERE channel='chrome' AND attempted_at IS NOT NULL")]
            hourly=sum(t>now-timedelta(hours=1) for t in attempts)
            daily=sum(t.astimezone(UK).date()==now.astimezone(UK).date() for t in attempts)
            available=min(1, 15-hourly, 40-daily, int(os.getenv('CLOSER_DESK_WA_MAX_PER_HOUR') or '15')-hourly,
                          int(os.getenv('CLOSER_DESK_WA_MAX_PER_DAY') or '40')-daily,
                          int(os.getenv('CLOSER_DAILY_AUTOSEND_MAX') or '30')-daily)
            for row in eligible:
                if len(result)>=available: break
                move=json.loads(row['payload'])
                if not c.execute("UPDATE closer_outbox SET state='sending',attempted_at=? WHERE id=? AND state='ready_for_desk'",(now.isoformat(),row['id'])).rowcount: continue
                result.append({'id':row['id'],'phone_e164':phone(move['to']),'chat_key':move['to'],
                    'last_inbound_at':max(x['ts'] for x in self.timeline(row['deal_id']) if x['channel']=='whatsapp' and x['direction']=='in'),
                    'text':move['text'],'deal_ref':self.customers.get_enquiry(row['deal_id'])['reference']})
        return result

    def desk_result(self,ident,status,sent_at,evidence_text):
        if status not in {'sent','failed','ambiguous'} or not evidence_text.strip(): raise ValueError('Result and evidence required')
        timestamp=dt(sent_at)
        if timestamp>self.clock()+timedelta(minutes=5): raise ValueError('Future result timestamp')
        with self.repo.transaction() as repo:
            c=repo._connection
            row=c.execute("SELECT * FROM closer_outbox WHERE id=? AND channel='chrome'",(ident,)).fetchone()
            if not row: raise ValueError('Unknown desk item')
            if row['state']==status: return {'id':ident,'state':status}
            if row['state']!='sending': raise ValueError('Desk item is not reserved; no retries')
            move=json.loads(row['payload'])
            c.execute('UPDATE closer_outbox SET state=?,sent_at=?,error=? WHERE id=?',
                (status,timestamp.isoformat() if status=='sent' else None,evidence_text,ident))
            if status=='sent':
                CustomerService(repo,mailboxes={}).log(row['deal_id'],'whatsapp_out',move['text']+' [Desk evidence: '+evidence_text+']',
                    occurred_at=timestamp.isoformat(),external_id='closer:'+str(ident))
        return {'id':ident,'state':status}

    def nurture(self):
        for e in self.repo.rows('customer_enquiries'):
            last_in=max((dt(x['ts']) for x in self.timeline(e['id']) if x['direction']=='in'),default=datetime(1970,1,1,tzinfo=timezone.utc))
            chases=self.rows("SELECT sent_at FROM closer_outbox WHERE deal_id=? AND chaser=1 AND state='sent'",(e['id'],))
            if sum(dt(x['sent_at'])>last_in for x in chases)>=3 and e['status'] not in {'won','lost','closed'}:
                self.repo.update('customer_enquiries',e['id'],stage='nurture',stage_entered_at=self.clock().isoformat(),status='nurture',next_action='Review after unanswered chasers',next_action_due=(self.clock()+timedelta(days=30)).date().isoformat())

    def tick(self):
        self.draft_tick()
        self.send_tick()

    def llm_state(self, key, value):
        with connection_scope(self.repo.db_path) as c:
            c.execute('INSERT INTO deal_closer_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                      (key,json.dumps(value)))

    def llm_health(self):
        used = sum(r['estimated_usd'] for r in self.rows('SELECT created_at,estimated_usd FROM closer_llm_usage')
                   if dt(r['created_at']).astimezone(UK).date() == self.clock().astimezone(UK).date())
        limit = float(os.getenv('CLOSER_LLM_DAILY_USD_MAX') or '5')
        alerts = self.rows("SELECT value FROM deal_closer_state WHERE key='llm_alert'")
        return {'estimated_usd_today':used,'daily_usd_max':limit,'budget_reached':used>=limit,
                'alert':json.loads(alerts[0]['value']) if alerts else None}

    def record_usage(self, *, deal_id, model, response, outcome, request_id=None):
        u = getattr(response,'usage',None)
        inp = getattr(u,'input_tokens',0) or 0
        out = getattr(u,'output_tokens',0) or 0
        read = getattr(u,'cache_read_input_tokens',0) or 0
        create = getattr(u,'cache_creation_input_tokens',0) or 0
        # Conservative estimate: reads at full input price; 5-minute writes at 1.25x.
        cost = ((inp+read+1.25*create)*float(os.getenv('CLOSER_LLM_PRICE_IN') or '4')
                + out*float(os.getenv('CLOSER_LLM_PRICE_OUT') or '20'))/1_000_000
        with connection_scope(self.repo.db_path) as c:
            c.execute('INSERT INTO closer_llm_usage(deal_id,created_at,model,request_id,input_tokens,output_tokens,cache_read_tokens,cache_creation_tokens,estimated_usd,outcome) VALUES (?,?,?,?,?,?,?,?,?,?)',
                      (deal_id,self.clock().isoformat(),model,request_id,inp,out,read,create,cost,outcome))

    def draft_selection(self, deal_ids=None):
        selected=[]
        for pack in self.queue(draft_candidates=True):
            e=pack['ledger']; now=self.clock()
            if deal_ids is not None and e['id'] not in deal_ids: continue
            entered=e.get('stage_entered_at') or e['created_at']
            elapsed=working_hours(entered,now) if e['stage'] in {'new','proposal','decision'} else (now-dt(entered)).total_seconds()/3600
            breached=int(elapsed>=pack['playbook']['dwell_hours'])
            fingerprint=self.context_key(e['id'])
            history=self.rows('SELECT * FROM closer_draft_history WHERE deal_id=?',(e['id'],))
            since_draft=0
            if history:
                since_draft=working_hours(history[0]['drafted_at'],now) if e['stage'] in {'new','proposal','decision'} else (now-dt(history[0]['drafted_at'])).total_seconds()/3600
            if not history or history[0]['context_key']!=fingerprint or (breached and (
                not history[0]['dwell_breached'] or since_draft>=max(1,pack['playbook']['dwell_hours']))):
                selected.append((pack,fingerprint,breached))
        return selected[:max(0,int(os.getenv('CLOSER_LLM_MAX_DEALS_PER_TICK') or '10'))]

    def draft_tick(self, deal_ids=None):
        from customers.closer_drafter import drafter, ClaudeApiDrafter, DrafterRefused, BudgetReached
        from customers.closer_ratecards import Ratecards
        # Codex is laptop-only; Railway never attempts a local executable.
        if self.drafter is None and (os.getenv('DRAFTER') or 'claude_api') == 'codex':
            return
        if not _draft_lock.acquire(blocking=False):
            return
        try:
            # Release stale drafts before selection so fresh inbound can be drafted now.
            for row in self.rows("SELECT * FROM closer_outbox WHERE state IN ('queued','approved','ready_for_desk')"):
                if row['context_key'] != self.context_key(row['deal_id']):
                    with connection_scope(self.repo.db_path) as c:
                        c.execute("UPDATE closer_outbox SET state='rejected',error='Context changed; draft again' WHERE id=? AND state IN ('queued','approved','ready_for_desk')",(row['id'],))
            engine=self.drafter or drafter()
            if isinstance(engine,ClaudeApiDrafter):
                engine.usage=self.record_usage
                engine.budget_check=lambda:self.llm_health()['budget_reached']
                engine.ratecards=Ratecards(self.repo.db_path).summaries
            for pack,fingerprint,breached in self.draft_selection(deal_ids):
                if self.llm_health()['budget_reached']:
                    break
                ident=pack['ledger']['id']
                context_before=self.context_key(ident)
                if context_before!=fingerprint:
                    continue
                try:
                    result=Move.model_validate(engine.draft(pack)).model_dump()
                    if result['deal_id']!=ident:
                        raise ValueError('Drafter returned wrong deal')
                    if self.context_key(ident)!=context_before:
                        continue  # Intake changed while the model was running.
                    self.submit(result)
                except BudgetReached:
                    break
                except Exception as exc:
                    import anthropic
                    if isinstance(exc,(anthropic.RateLimitError,anthropic.APIConnectionError)) or (
                        isinstance(exc,anthropic.APIStatusError) and exc.status_code>=500):
                        continue  # No history/outbox mutation: eligible next tick.
                    if isinstance(exc,(DrafterRefused,ValueError)):
                        if self.context_key(ident)!=context_before:
                            continue
                        reason='drafter refused' if isinstance(exc,DrafterRefused) else 'Invalid drafter output; owner review required'
                        self.submit({'deal_id':ident,'action':'call_task','channel':'manual','to':'',
                                     'text':reason,'category':'approval','ballpark':None,'reason':reason})
                    else:
                        # Log only class/status, never SDK payloads, headers or secrets.
                        alert={'error':type(exc).__name__,'status':getattr(exc,'status_code',None),'at':self.clock().isoformat()}
                        logger.error('Cloud drafter health alert: %s',type(exc).__name__)
                        self.llm_state('llm_alert',alert)
                        continue
                with connection_scope(self.repo.db_path) as c:
                    c.execute('INSERT INTO closer_draft_history VALUES (?,?,?,?) ON CONFLICT(deal_id) DO UPDATE SET context_key=excluded.context_key,dwell_breached=excluded.dwell_breached,drafted_at=excluded.drafted_at',
                              (ident,fingerprint,breached,self.clock().isoformat()))
        except Exception as exc:
            self.llm_state('llm_alert',{'error':type(exc).__name__,'at':self.clock().isoformat()})
        finally:
            _draft_lock.release()

    def close_list(self):
        packs=self.queue(include_pending=True); today=self.clock().astimezone(UK).date(); yesterday=today-timedelta(days=1)
        sent=[x for x in self.rows("SELECT * FROM closer_outbox WHERE state='sent' AND sent_at IS NOT NULL") if dt(x['sent_at']).astimezone(UK).date()==yesterday]
        counts={'replies_sent':sum(json.loads(x['payload'])['action'] in {'message','supplier_rfq'} for x in sent),
            'calls_booked':0,'ballparks_sent':sum(bool(json.loads(x['payload']).get('ballpark')) for x in sent),'deposits':0}
        activities=self.repo.rows('customer_activities')
        counts['calls_booked']=sum(a['kind']=='meeting' and dt(a['occurred_at']).astimezone(UK).date()==yesterday for a in activities)
        counts['deposits']=sum(e['status']=='won' and e.get('closed_at') and dt(e['closed_at']).astimezone(UK).date()==yesterday for e in self.repo.rows('customer_enquiries'))
        calls=sorted([p for p in packs if p['ledger']['stage'] in {'new','proposal','decision'}],key=lambda p:-float(p['ledger'].get('est_value_gbp') or 0)*({'new':1,'proposal':3,'decision':4}[p['ledger']['stage']]))
        from customers.deal_closer import working_due
        overdue=[x for x in self.rows("SELECT m.id,m.campaign_id,m.recipient,m.sent_at FROM rfq_messages m WHERE m.status='sent' AND m.sent_at IS NOT NULL AND m.replied_at IS NULL AND NOT EXISTS(SELECT 1 FROM rfq_replies r WHERE r.message_id=m.id)") if self.clock()>=working_due(x['sent_at'])]
        return {'llm':self.llm_health(),'urgent':[p for p in packs if p['urgent']],'calls':calls,'closest_to_deposit':[p for p in packs if p['ledger']['stage'] in {'proposal','decision'}],
            'supplier_quotes_overdue':overdue,'desk_health':self.desk_health(),'gaps':self.gaps(),'owner':self.approvals(),'yesterday':counts,'metric_notes':'calls_booked counts logged meetings; deposits counts explicitly won records; confirm evidence on timeline'}


def parse_bulk(command):
    result=[]
    if not isinstance(command,str) or len(command)>2000: raise ValueError('Invalid bulk command')
    for part in command.split(','):
        match=re.fullmatch(r'\s*(?:(ok|no)\s+)?(\d+)(?:\s*-\s*(\d+))?(?:\s+(ok|no))?\s*',part,re.I)
        if not match: raise ValueError('Use: ok 1-5, 7 no')
        prefix,start,end,suffix=match.groups()
        if prefix and suffix and prefix.lower()!=suffix.lower(): raise ValueError('Conflicting decision')
        decision=(suffix or prefix or 'ok').lower()
        start,end=int(start),int(end or start)
        if start<1 or end<start or end-start>100: raise ValueError('Invalid approval range')
        result.extend((n,'approve' if decision=='ok' else 'reject') for n in range(start,end+1))
    if len({n for n,_ in result})!=len(result): raise ValueError('Duplicate card')
    return result
