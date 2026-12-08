"""Migration 56 definitions, shared by fresh databases and upgrades."""
COLUMNS = [
 ('stage', "TEXT NOT NULL DEFAULT 'new' CHECK(stage IN ('new','qualified','priced','proposal','decision','won','lost','nurture'))"),
 ('stage_entered_at','TEXT'), ('est_value_gbp','REAL'), ('they_wrote_last','INTEGER NOT NULL DEFAULT 0'),
 ('blocker_note','TEXT'), ('blocker_party',"TEXT NOT NULL DEFAULT 'none'"),
 ('deadline_hook','TEXT'), ('deadline_at','TEXT'), ('owner_approved_lead_time','TEXT'),
 ('contact_stopped_at','TEXT'), ('closer_reviewed_at','TEXT')
] + [(f'last_{direction}_at_{channel}','TEXT') for channel in ('whatsapp','email','call','indeed') for direction in ('in','out')]
SQL = """
CREATE TABLE IF NOT EXISTS supplier_contacts(id INTEGER PRIMARY KEY,supplier_id INTEGER REFERENCES suppliers(id),phone_e164 TEXT UNIQUE,email TEXT UNIQUE,chat_id TEXT UNIQUE,label TEXT);
CREATE TABLE IF NOT EXISTS whatsapp_messages(id INTEGER PRIMARY KEY,wamid TEXT NOT NULL UNIQUE,phone_e164 TEXT,direction TEXT NOT NULL CHECK(direction IN ('in','out')),source TEXT NOT NULL,ts TEXT NOT NULL,type TEXT,text TEXT,media_id TEXT,filename TEXT,mime TEXT,raw_json TEXT NOT NULL,deal_id INTEGER REFERENCES customer_enquiries(id),supplier_id INTEGER REFERENCES suppliers(id),chat_id TEXT,status TEXT,processed_at TEXT,attachment_names TEXT,chat_name TEXT,evidence_text TEXT);
CREATE INDEX IF NOT EXISTS wa_deal_ts ON whatsapp_messages(deal_id,ts);
CREATE TABLE IF NOT EXISTS closer_outbox(id INTEGER PRIMARY KEY,move_key TEXT NOT NULL UNIQUE,context_key TEXT,deal_id INTEGER NOT NULL REFERENCES customer_enquiries(id),channel TEXT,payload TEXT NOT NULL,category TEXT NOT NULL,guardrail_result TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','approved','ready_for_desk','sending','sent','failed','ambiguous','rejected')),created_at TEXT NOT NULL,approved_at TEXT,attempted_at TEXT,sent_at TEXT,provider_id TEXT,error TEXT,chaser INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS closer_triage(id INTEGER PRIMARY KEY,contact TEXT NOT NULL UNIQUE,first_text TEXT,created_at TEXT NOT NULL,customer_id INTEGER REFERENCES customers(id));
"""
def statements():
    return [s for s in SQL.split(';') if s.strip()] + ["UPDATE customer_enquiries SET stage=CASE status WHEN 'qualifying' THEN 'new' WHEN 'quoting' THEN 'qualified' WHEN 'quote sent' THEN 'proposal' WHEN 'negotiating' THEN 'decision' WHEN 'won' THEN 'won' WHEN 'lost' THEN 'lost' WHEN 'closed' THEN 'lost' WHEN 'nurture' THEN 'nurture' WHEN 'not responding' THEN 'nurture' ELSE 'new' END,stage_entered_at=coalesce(updated_at,created_at)"]
