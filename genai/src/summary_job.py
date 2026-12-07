"""Refresh and review restaurant summaries using the shared mart adapter."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from generate_summaries import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    RestaurantSummarizer,
    validate_generated_summary_result,
)
from llm_client import configured_client
from prepare_summary_history import prepare_summary_history
from warehouse import Warehouse

TABLE = 'restaurant_summaries'
KEYS = ('license_number', 'provider', 'model', 'prompt_version', 'prompt_sha256')
PROMPT_HASH = hashlib.sha256(SYSTEM_PROMPT.encode('utf-8')).hexdigest()
REVIEW_FIELDS = [*KEYS, 'source_hash', 'summary', 'claims_json', 'evidence_json', 'review_status', 'reviewer', 'review_note']


def content_hash(bundle):
    """Use source content rather than a moving calendar cutoff for refresh caching."""
    payload = {k: v for k, v in bundle.items() if k not in ('as_of', 'source_hash')}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def refresh(w, establishments, cutoff, n, client, keep_going=False, log=print):
    """Summarize each establishment, reusing stored summaries whose evidence is unchanged.

    A generation or validation failure is stored as 'generation_failed' and raised. With keep_going
    the batch moves on to the next establishment instead; the failure stays in the returned rows.
    """
    licenses = [e['license_number'] for e in establishments]
    if not licenses:
        return []
    version = dict(provider=client.provider, model=client.model, prompt_version=PROMPT_VERSION, prompt_sha256=PROMPT_HASH)
    inspections, violations = w.history(licenses, cutoff)
    per_inspection, per_violation = defaultdict(list), defaultdict(list)
    for row in inspections:
        per_inspection[row['license_number']].append(row)
    for row in violations:
        per_violation[row['license_number']].append(row)
    existing = {}
    if w.table_exists(TABLE):
        records = w.rows(f'''SELECT * FROM `{w.output}.{TABLE}`
            WHERE license_number IN UNNEST(@licenses) AND provider=@provider AND model=@model
              AND prompt_version=@prompt_version AND prompt_sha256=@prompt_sha256''', licenses=licenses, **version)
        existing = {r['license_number']: r for r in records}
        if len(existing) != len(records):
            raise ValueError('Duplicate current summary keys')
    summarizer = RestaurantSummarizer(client)
    output = []
    for e in establishments:
        license_number = e['license_number']
        name = e.get('business_name')
        # A missing name is not an invented business name; use the verified identifier.
        bundle = prepare_summary_history(per_inspection[license_number], per_violation[license_number],
            license_number, name.strip() if name and name.strip() else f'License {license_number}', cutoff.isoformat(), n)
        content = content_hash(bundle)
        old = existing.get(license_number)
        if old and old['content_hash'] == content and old['review_status'] != 'generation_failed':
            if old['summary']:
                verified = validate_generated_summary_result({'claims': json.loads(old['claims_json'])}, json.loads(old['evidence_json']))
                if verified['summary'] != old['summary']:
                    raise ValueError('Stored summary does not match its validated claims')
            output.append(old)
            continue
        row = {**version, 'license_number': license_number, 'source_hash': bundle['source_hash'],
               'content_hash': content, 'as_of': cutoff.isoformat(), 'summary': '',
               'claims_json': '[]', 'evidence_json': json.dumps(bundle, ensure_ascii=False),
               'review_status': 'no_evidence', 'reviewer': '', 'review_note': '',
               'generated_at': datetime.now(timezone.utc).isoformat()}
        if bundle['inspections']:
            try:
                if not client.live_enabled:
                    raise RuntimeError('Live generation requires explicit authorization')
                result = summarizer.summarize_bundle(bundle)
                if result['status'] != 'ok':
                    raise ValueError('Expected live generated summary')
                row.update(summary=result['summary'], claims_json=json.dumps(result['claims'], ensure_ascii=False),
                           review_status='pending')
            except Exception as exc:
                row['review_status'] = 'generation_failed'
                w.upsert(TABLE, [row], KEYS)
                if not (keep_going and client.live_enabled):
                    raise
                log(f'License {license_number}: no summary ({type(exc).__name__}: {exc}); stored as generation_failed')
                output.append(row)
                continue
        w.upsert(TABLE, [row], KEYS)
        output.append(row)
    return output


def publish_reviews(w, path):
    with path.open(newline='', encoding='utf-8') as f:
        reviews = list(csv.DictReader(f))
    seen = set()
    for row in reviews:
        status = row.get('review_status')
        if status not in ('approved', 'rejected'):
            continue
        if not row.get('reviewer', '').strip():
            raise ValueError('Completed review requires reviewer')
        keys = tuple(row[k] for k in KEYS) + (row['source_hash'],)
        if keys in seen:
            raise ValueError('Duplicate review record')
        seen.add(keys)
        current = w.rows(f'''SELECT review_status FROM `{w.output}.{TABLE}`
            WHERE license_number=@license_number AND provider=@provider AND model=@model
              AND prompt_version=@prompt_version AND prompt_sha256=@prompt_sha256 AND source_hash=@source_hash
              AND review_status IN ('pending','approved','rejected')''',
            **{k: row[k] for k in KEYS}, source_hash=row['source_hash'])
        if len(current) != 1:
            raise ValueError('Review refers to missing, changed, or ineligible evidence')
        w.query(f'''UPDATE `{w.output}.{TABLE}`
            SET review_status=@status, reviewer=@reviewer, review_note=@note
            WHERE license_number=@license_number AND provider=@provider AND model=@model
              AND prompt_version=@prompt_version AND prompt_sha256=@prompt_sha256 AND source_hash=@source_hash
              AND review_status IN ('pending','approved','rejected')''',
            **{k: row[k] for k in KEYS}, source_hash=row['source_hash'], status=status,
            reviewer=row['reviewer'], note=row.get('review_note', ''))


def read_license_file(path, limit=500):
    """License numbers, one per line, in file order. Blank lines and # comments are skipped."""
    licenses = [line.split('#', 1)[0].strip() for line in path.read_text(encoding='utf-8').splitlines()]
    licenses = [value for value in licenses if value]
    if not licenses:
        raise ValueError(f'No license numbers in {path}')
    if len(set(licenses)) != len(licenses):
        raise ValueError(f'Duplicate license numbers in {path}')
    if len(licenses) > limit:
        raise ValueError(f'{len(licenses)} licenses in {path}; at most {limit} per run')
    return licenses


def listed_establishments(w, licenses):
    """Establishments for the given licenses, in the given order; every license must exist in the marts."""
    rows = w.rows(f'''SELECT CAST(license_number AS STRING) AS license_number, business_name
        FROM `{w.marts}.dim_establishment` WHERE CAST(license_number AS STRING) IN UNNEST(@licenses)''',
        licenses=list(licenses))
    found = {r['license_number']: r for r in rows}
    if len(found) != len(rows):
        raise ValueError('More than one establishment row for a license')
    missing = [license_number for license_number in licenses if license_number not in found]
    if missing:
        raise ValueError(f'Establishments not found: {", ".join(missing)}')
    return [found[license_number] for license_number in licenses]


def summarized_establishments(w, client, limit, after=''):
    """Establishments that already have a summary under this model and prompt, in license order."""
    if not w.table_exists(TABLE):
        return []
    return w.rows(f'''SELECT CAST(e.license_number AS STRING) AS license_number, e.business_name
        FROM `{w.marts}.dim_establishment` e
        JOIN (SELECT DISTINCT license_number FROM `{w.output}.{TABLE}`
              WHERE provider=@provider AND model=@model AND prompt_version=@prompt_version
                AND prompt_sha256=@prompt_sha256) s
          ON CAST(e.license_number AS STRING) = s.license_number
        WHERE CAST(e.license_number AS STRING) > @after
        ORDER BY license_number LIMIT @n''',
        provider=client.provider, model=client.model, prompt_version=PROMPT_VERSION,
        prompt_sha256=PROMPT_HASH, after=after, n=limit)


def refresh_existing(w, client, as_of, limit=100, recent_inspections=5, log=print):
    """Re-check every restaurant that already has a summary; return counts by review status.

    A restaurant whose recent history is unchanged keeps its stored summary (no model call).
    New evidence produces a new summary in 'pending', which replaces the old one until reviewed.
    """
    counts = Counter()
    after = ''
    while True:
        establishments = summarized_establishments(w, client, limit, after)
        if not establishments:
            break
        for row in refresh(w, establishments, as_of, recent_inspections, client):
            counts[row['review_status']] += 1
        after = establishments[-1]['license_number']
        log(f'Re-checked summaries through license {after}: {dict(counts)}')
        if len(establishments) < limit:
            break
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--existing', action='store_true',
                        help='Re-check only restaurants that already have a summary (the scheduled refresh)')
    parser.add_argument('--license-number')
    parser.add_argument('--licenses-file', type=Path,
                        help='Summarize exactly these restaurants: one license number per line (e.g. a demo list)')
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--all', action='store_true', help='Process the establishment population in bounded batches')
    parser.add_argument('--after-license', default='')
    parser.add_argument('--recent-inspections', type=int, default=5)
    parser.add_argument('--as-of', type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument('--review-file', type=Path)
    parser.add_argument('--publish-reviews', type=Path)
    parser.add_argument('--keep-going', action='store_true',
                        help='If one restaurant fails generation or validation, store it as generation_failed, '
                             'continue with the rest, and exit non-zero at the end')
    args = parser.parse_args()
    if not 1 <= args.limit <= 500 or not 1 <= args.recent_inspections <= 20:
        parser.error('limit must be 1..500 and recent-inspections 1..20')
    if args.all and args.license_number:
        parser.error('Choose all establishments or one license')
    if args.existing and (args.all or args.license_number or args.review_file):
        parser.error('--existing re-checks stored summaries only; it takes no license, --all or review file')
    if args.licenses_file and (args.all or args.license_number or args.existing):
        parser.error('--licenses-file is its own list; it takes no --all, --license-number or --existing')
    if args.keep_going and args.existing:
        parser.error('--keep-going is for new summaries; --existing stops at the first failure')
    w = Warehouse()
    if args.publish_reviews:
        publish_reviews(w, args.publish_reviews)
        return
    client = configured_client('summary')
    if client.provider not in ('gemini', 'vertex') or not client.model or not client.live_enabled:
        raise RuntimeError('Configure an authorized live model for summary refresh')
    if args.existing:
        print(json.dumps(refresh_existing(w, client, args.as_of, args.limit, args.recent_inspections)))
        return
    after = args.after_license
    # Resolve the list before any review file is created, so a bad license leaves nothing behind.
    listed = listed_establishments(w, read_license_file(args.licenses_file)) if args.licenses_file else None
    stream = None
    failed = []
    try:
        if args.review_file:
            args.review_file.parent.mkdir(parents=True, exist_ok=True)
            stream = args.review_file.open('x', newline='', encoding='utf-8')
            writer = csv.DictWriter(stream, fieldnames=REVIEW_FIELDS, extrasaction='ignore')
            writer.writeheader()
        while True:
            establishments = listed if listed is not None else w.establishments(args.limit, after, args.license_number)
            if not establishments:
                if args.license_number:
                    raise ValueError('Establishment not found')
                break
            output = refresh(w, establishments, args.as_of, args.recent_inspections, client, args.keep_going)
            failed += [row['license_number'] for row in output if row['review_status'] == 'generation_failed']
            if stream:
                writer.writerows(row for row in output if row['review_status'] == 'pending')
                stream.flush()
            after = establishments[-1]['license_number']
            print(f'Processed through license {after}; {len(output)} summary records in batch')
            if listed is not None or args.license_number or not args.all or len(establishments) < args.limit:
                break
    finally:
        if stream:
            stream.close()
    if failed:
        sys.exit(f'No summary for {len(failed)} establishment(s), stored as generation_failed: {", ".join(failed)}')


if __name__ == '__main__':
    main()
