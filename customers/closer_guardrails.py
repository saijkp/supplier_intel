"""Deterministic send policy, independent of drafter classifications."""
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from customers.closer_contacts import phone
UK=ZoneInfo('Europe/London')
STAGES={'new':(2,'Reply and ask for a call'),'qualified':(24,'Send an estimated ballpark range'),
 'priced':(48,'Send proposal and proof pack'),'proposal':(36,'Propose a decision call'),
 'decision':(36,'Call to unblock deposit; payment needs approval'),'won':(0,'Inspection report then review request')}

def dt(value):
    result=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result

def working_hours(start,end):
    start,end=dt(start).astimezone(UK),dt(end).astimezone(UK)
    total=0
    day=start.replace(hour=0,minute=0,second=0,microsecond=0)
    while day.date()<=end.date():
        if day.weekday()<6:
            lo=max(start,day.replace(hour=8)); hi=min(end,day.replace(hour=20))
            total+=max(0,(hi-lo).total_seconds()/3600)
        day+=timedelta(days=1)
    return total

def quiet(now):
    now=now.astimezone(UK)
    return now.weekday()==6 or not 8<=now.hour<20

def enabled(key): return os.getenv(key,'false').lower()=='true'

def is_chaser(move):
    return bool(re.search(r'\b(chas(?:e|er|ing)|nudge|follow.?up|did you receive|check(?:ing)? (?:you|in)|still interested)\b',move['text']+' '+move['reason'],re.I))

class GuardrailChecker:
    def check(self,move,deal,customer,*,suppliers=(),foreign=(),now=None,chasers=(),daily=0):
        now=now or datetime.now(timezone.utc)
        text=move['text']; reasons=[]; blocked=[]; defer=[]
        supplier=move['action']=='supplier_rfq'
        recipient=move['to'].strip().lower()
        if move['action'] in {'message','supplier_rfq'}:
            if move['channel']=='email' and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',recipient): blocked.append('Invalid email recipient')
            if move['channel']=='chrome' and not (phone(recipient) or any(recipient==str(c.get('chat_id') or '').lower() for c in suppliers)): blocked.append('Invalid Chrome recipient')
        def same(contact):
            return bool(recipient) and (recipient==str(contact.get('email') or '').strip().lower() or recipient==str(contact.get('chat_id') or '').lower() or
                bool(phone(recipient)) and phone(recipient) in {phone(contact.get('phone')),phone(contact.get('whatsapp')),phone(contact.get('phone_e164'))})
        if supplier:
            if not any(same(c) for c in suppliers): blocked.append('Supplier recipient is not a registered supplier contact')
            private=[customer.get('name'),customer.get('address'),customer.get('postcode'),customer.get('town'),customer.get('location')]
            private+=str(customer.get('name') or '').split()
            private+=str(customer.get('address') or '').split(',')
            private+=re.split(r'[,;\n]',str(customer.get('location') or ''))
            # Ledger qualification is customer supplied and may contain location separately.
            location=(deal.get('qualification') or {}).get('location')
            private+=[location]
            private+=re.split(r'[,;\n]',str(location or ''))
            for value in private:
                if isinstance(value,str) and len(value.strip())>=3 and value.strip().lower() in text.lower():
                    blocked.append('Customer identity or address in supplier message'); break
        elif not same(customer): blocked.append('Recipient does not equal deal contact')
        for other in foreign:
            ref=other.get('reference')
            if ref and ref.lower() in text.lower(): reasons.append('Wrong-deal reference/content')
            # Exact itemised amounts from other deals are sensitive even without a reference.
            for amount in other.get('amounts',[]):
                if amount in text and amount not in deal.get('own_amounts',[]): reasons.append('Wrong-deal price content')
        approved=deal.get('owner_approved_lead_time')
        date_pattern=r'\b(?:deliver(?:ed|y)?\s+by|arrive\s+on|in\s+\d+\s+(?:weeks?|days?)|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)|20\d{2}-\d{2}-\d{2})\b'
        stripped=text.replace(approved,'') if approved else text
        if re.search(date_pattern,stripped,re.I): reasons.append('Unapproved lead time or future date')
        if re.search(r'(?:fee|commission|margin).{0,30}\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*%.{0,30}(?:fee|commission|margin)',text,re.I): blocked.append('Fee percentage')
        if re.search(r'\b(?:GB\s*\d[\d\s]{7,13}|VAT\s*(?:no\.?|number|reg(?:istration)?)[\s:#]*[A-Z0-9][A-Z0-9\s]{6,})',text,re.I): blocked.append('VAT number')
        if re.search(r'\+\s*VAT|ex(?:cluding)?\s*VAT',text,re.I): blocked.append('Consumer prices must include VAT')
        payment=re.search(r'\b(deposit|payment|invoice|pay|bank transfer)\b',text,re.I)
        if payment:
            reasons.append('Payment requires owner approval')
            if re.findall(r'(\d+(?:\.\d+)?)\s*%',text)!=['50','50']: blocked.append('Payment percentages must be exactly 50/50')
            if not re.search(r'50\s*%\s*deposit\s*[/,;]\s*50\s*%\s*after\s+pre.shipment\s+inspection',text,re.I): blocked.append('Payment terms must be 50% deposit / 50% after pre-shipment inspection')
        ball=move.get('ballpark')
        ball_ok=False
        if ball:
            ball_ok=(ball['confidence'] in {'MEDIUM','HIGH'} and enabled('CLOSER_BALLPARK_AUTOSEND')
                and 'typically' in text.lower() and 'firm price once we have drawings/measurements' in text.lower()
                and all(str(int(ball[k])) in text.replace(',','') for k in ('low','high')))
            amounts=re.findall(r'\u00a3\s*([\d,]+(?:\.\d+)?)',text)
            ball_ok=ball_ok and len(amounts)==2 and [float(x.replace(',','')) for x in amounts]==[ball['low'],ball['high']]
            if not ball_ok: reasons.append('Ballpark requires approval or correct estimate wording')
        if re.search(r'£|\b(?:GBP|USD|EUR)\s*\d|\b(?:price|cost|quote)\s*(?:is|of|:)\s*\d',text,re.I) and not ball_ok:
            reasons.append('Price requires approval')
        # Only a narrow positive routine vocabulary can auto-send; uncertainty fails closed.
        sentences=[x.strip() for x in re.split(r'[.!?\n]+',text) if x.strip()]
        routine_patterns=[
            r'(?:hello|hi)(?:,)?',
            r'thank (?:you|you for your (?:enquiry|message))',
            r'we have received your (?:enquiry|message)',
            r'(?:hello, )?did you receive (?:the information we sent|our (?:message|quotation|quote|proposal))',
            r'(?:hello, )?(?:would you like to|can we) (?:arrange|book) a call(?: to discuss your project)?',
            r'when (?:would you be|are you) available for a call',
            r'(?:hello, )?(?:are you still interested|would you like to continue with your enquiry)',
            r'(?:we are )?(?:following up|checking in)(?: on your enquiry)?',
            r'please (?:send an update|update us|send your quotation|send your quote)',
            r'we can arrange a call',
            r'(?:hello, )?your quotation is ready for review',
            r'would you like to discuss it on a call',
        ]
        routine=bool(sentences) and all(any(re.fullmatch(p,s,re.I) for p in routine_patterns) for s in sentences)
        # Owner decision 8 Dec: routine auto-send covers acknowledgements, checks, chasers and call
        # booking in natural wording. A drafter-classified routine message is accepted when it is short
        # and every deterministic check above/below passes; anything flagged still needs approval.
        max_len=int(os.getenv('CLOSER_ROUTINE_MAX_CHARS') or '700')
        drafted_routine=move.get('category')=='routine' and move['action']=='message' and 0<len(text.strip())<=max_len
        if not (routine or drafted_routine or ball_ok): reasons.append('Not confidently a routine message')
        if re.search(r'\b(?:we (?:will|shall|can guarantee)|guarantee|agreed price|confirm(?:ed)? (?:delivery|order|scope|terms))\b',stripped,re.I): reasons.append('New commitment')
        # Deadline promises ("I'll send it by Friday", "next week") are new commitments.
        if re.search(r"\b(?:by|before|until)\s+(?:mon|tues|wednes|thurs|fri|satur|sun)day\b|\bby\s+(?:tomorrow|tonight|the end of|end of|next)\b|\b(?:this|next)\s+week\b|\bwithin\s+\d+\s*(?:hours?|days?|weeks?)\b",stripped,re.I): reasons.append('Deadline promise')
        if re.search(r'\b(?:discount|refund|free of charge|money back|warranty)\b',stripped,re.I): reasons.append('Commercial term')
        if quiet(now): defer.append('Outside Mon-Sat 08:00-20:00 UK')
        if deal.get('contact_stopped_at'): blocked.append('Contact opted out')
        if is_chaser(move):
            recent=[x for x in chasers if dt(x)>=now-timedelta(days=7)]
            if len(recent)>=2: defer.append('Two automated chasers in seven days')
            if len(chasers)>=3: defer.append('Three unanswered chasers; nurture')
        if daily>=int(os.getenv('CLOSER_DAILY_AUTOSEND_MAX') or '30'): defer.append('Global daily auto-send cap')
        return {'blocked':list(dict.fromkeys(blocked)), 'approval':list(dict.fromkeys(reasons)), 'defer':defer,
                'pass':not(blocked or reasons or defer)}
