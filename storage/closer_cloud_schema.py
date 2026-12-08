"""Migration 57: cloud drafter accounting, selection and cached private cards."""
SQL = """
CREATE TABLE IF NOT EXISTS closer_llm_usage (
 id INTEGER PRIMARY KEY, deal_id INTEGER NOT NULL REFERENCES customer_enquiries(id),
 created_at TEXT NOT NULL, model TEXT NOT NULL, request_id TEXT,
 input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
 cache_read_tokens INTEGER NOT NULL, cache_creation_tokens INTEGER NOT NULL,
 estimated_usd REAL NOT NULL, outcome TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS closer_usage_date ON closer_llm_usage(created_at);
CREATE TABLE IF NOT EXISTS closer_draft_history (
 deal_id INTEGER PRIMARY KEY REFERENCES customer_enquiries(id), context_key TEXT NOT NULL,
 dwell_breached INTEGER NOT NULL, drafted_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS closer_ratecards (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
 parsed_at TEXT NOT NULL, summary TEXT NOT NULL);
"""
