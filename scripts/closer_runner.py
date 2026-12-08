"""Hourly laptop runner. No sends: only authenticated queue reads/draft submissions."""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
from customers.closer_drafter import drafter


def run(client, writer, dry_run=True):
    response = client.get('/deal-closer/queue')
    response.raise_for_status()
    counts = {'drafted': 0, 'submitted': 0, 'failed': 0}
    for pack in response.json():
        try:
            move = writer.draft(pack)
            if move.deal_id != pack['ledger']['id']:
                raise ValueError('Wrong deal')
            counts['drafted'] += 1
            if not dry_run:
                result = client.post('/deal-closer/moves', json=move.model_dump())
                result.raise_for_status()
                counts['submitted'] += 1
        except Exception:
            # Never print prompts, contacts, provider errors or credentials.
            counts['failed'] += 1
    return counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--submit', action='store_true', help='Submit drafts; default is dry run')
    args = parser.parse_args()
    if (os.getenv('DRAFTER') or 'codex') != 'codex':
        raise SystemExit('The laptop fallback requires DRAFTER=codex; cloud drafting runs in the worker')
    base = os.getenv('SUPPLIER_INTEL_API_URL')
    token = os.getenv('SUPPLIER_INTEL_API_TOKEN')
    if not base or not token:
        raise SystemExit('Set SUPPLIER_INTEL_API_URL and SUPPLIER_INTEL_API_TOKEN locally')
    if not base.startswith('https://') and not base.startswith('http://127.0.0.1'):
        raise SystemExit('HTTPS is required')
    with httpx.Client(base_url=base.rstrip('/'), headers={'Authorization': 'Bearer ' + token}, timeout=60) as client:
        from customers.closer_drafter import CodexDrafter
        print(run(client, CodexDrafter(), dry_run=not args.submit))


if __name__ == '__main__':
    main()
