"""Warehouse jobs for distinct-description tagging, evaluation and feature handoff."""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from build_theme_features import (
    FEATURE_SCHEMA_VERSION,
    MODEL_FEATURE_COLUMNS,
    build_theme_features,
)
from contracts import canonicalize_description
from llm_client import configured_client
from tag_evaluation import (
    DEFAULT_DIR,
    SPLITS,
    description_population,
    draw_calibration,
    draw_sample,
    run_evaluation,
    summary_lines,
    write_calibration,
    write_sample,
)
from tag_violations import (
    OVERRIDES,
    PROMPT_SHA256,
    PROMPT_VERSION,
    ViolationTagger,
    validate_tagging_result,
)
from warehouse import Warehouse

TAG_TABLE = 'violation_theme_tags'
TAG_KEYS = ('description_key', 'provider', 'model', 'prompt_version', 'prompt_sha256')
PROMPT_HASH = PROMPT_SHA256  # prompt plus any fixed overrides


def tag_version(client):
    if client.provider not in ('gemini', 'vertex') or not client.model:
        raise ValueError('Configure a real provider and model for warehouse jobs')
    return dict(provider=client.provider, model=client.model, prompt_version=PROMPT_VERSION)


def distinct_descriptions(rows):
    """Use the original casefold/whitespace equivalence, not a new SQL rule."""
    result = {}
    for row in rows:
        key = canonicalize_description(row['violation_description'])
        result.setdefault(key, row['violation_description'])
    return result


def cached_tags(w, version):
    if not w.table_exists(TAG_TABLE):
        return {}
    rows = w.rows(f'''SELECT * FROM `{w.output}.{TAG_TABLE}`
        WHERE provider=@provider AND model=@model AND prompt_version=@prompt_version
          AND prompt_sha256=@prompt_sha256''', **version, prompt_sha256=PROMPT_HASH)
    lookup = {}
    for row in rows:
        key = canonicalize_description(row['violation_description'])
        if row['description_key'] != key or key in lookup:
            raise ValueError('Conflicting or duplicate tag cache key')
        validate_tagging_result({'theme': row['theme'], 'reason': row['reason']})
        lookup[key] = {**row, 'status': 'ok'}
    return lookup


def write_features(w, establishments, cutoff, lookup, version):
    licenses = [e['license_number'] for e in establishments]
    if not licenses:
        return 0
    inspections, violations = w.history(licenses, cutoff)
    per_inspection = defaultdict(list)
    per_violation = defaultdict(list)
    for row in inspections:
        per_inspection[row['license_number']].append(row)
    for row in violations:
        per_violation[row['license_number']].append(row)
    rows = []
    for license_number in licenses:
        history = per_inspection[license_number]
        predictions = [dict(prediction_id=r['inspection_id'], license_number=license_number,
                            feature_as_of=r['inspection_date']) for r in history if r['is_routine']]
        for result in build_theme_features(history, per_violation[license_number], lookup.values(), predictions, version):
            rows.append({
                'inspection_id': result['prediction_id'], 'license_number': license_number,
                'feature_as_of': result['feature_as_of'], **version, 'prompt_sha256': PROMPT_HASH,
                'feature_schema_version': FEATURE_SCHEMA_VERSION,
                'has_inspection_history': result['has_inspection_history'],
                'history_quality_json': json.dumps(result['history_quality'], sort_keys=True),
                'window_quality_json': json.dumps(result['window_quality'], sort_keys=True),
                **{c: result[c] for c in MODEL_FEATURE_COLUMNS},
            })
    w.upsert('historical_theme_features', rows,
             ('inspection_id', 'provider', 'model', 'prompt_version', 'prompt_sha256', 'feature_schema_version'),
             types={**{c: 'BOOLEAN' if c.endswith('_latest_inspection') else 'INTEGER' for c in MODEL_FEATURE_COLUMNS},
                    'has_inspection_history': 'BOOLEAN', 'feature_as_of': 'DATE'})
    return len(rows)


def description_counts(w):
    """Non-blank violation descriptions in the marts with their row counts, most frequent first."""
    return w.rows(f'''SELECT violation_description, COUNT(*) AS n
        FROM `{w.marts}.fct_violations` WHERE NULLIF(TRIM(violation_description),'') IS NOT NULL
        GROUP BY 1 ORDER BY n DESC, violation_description''')


def tag_pending(w, client, limit):
    """Tag up to `limit` normalized descriptions that have no tag under this version yet.

    Existing tags are never replaced. The model is called only for new descriptions.
    """
    distinct = distinct_descriptions(description_counts(w))
    version = tag_version(client)
    lookup = cached_tags(w, version)
    pending = [(key, desc) for key, desc in distinct.items() if key not in lookup]
    todo = pending[:max(limit, 0)]
    if todo and not client.live_enabled:
        raise RuntimeError('Live generation requires explicit authorization')
    tagger = ViolationTagger(client)
    for key, desc in todo:
        record = tagger.tag_one(desc)
        row = {**version, 'prompt_sha256': PROMPT_HASH, 'description_key': key,
               'violation_description': record['violation_description'], 'theme': record['theme'],
               'reason': record['reason'], 'generated_at': datetime.now(timezone.utc).isoformat()}
        w.upsert(TAG_TABLE, [row], TAG_KEYS, update=False)
    return {'descriptions': len(distinct), 'tagged_before': len(distinct) - len(pending),
            'tagged_now': len(todo), 'pending': len(pending) - len(todo)}


def build_features(w, client, as_of, limit=500, after='', license_number=None, all_establishments=True, log=print):
    """Write point-in-time theme features for establishments, in batches of `limit`; return the row count."""
    version = tag_version(client)
    lookup = cached_tags(w, version)
    if not lookup:
        raise ValueError('Tag cache is empty; complete tagging before feature generation')
    count = 0
    while True:
        establishments = w.establishments(limit, after, license_number)
        if not establishments:
            if license_number:
                raise ValueError('Establishment not found')
            break
        count += write_features(w, establishments, as_of, lookup, version)
        after = establishments[-1]['license_number']
        log(f'Processed through license {after}; {count} feature rows')
        if license_number or not all_establishments or len(establishments) < limit:
            break
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job', choices=['profile', 'sample', 'tag', 'evaluate', 'features'])
    parser.add_argument('--limit', type=int, default=20, help='Maximum new classifications or establishments per batch')
    parser.add_argument('--sample-dir', type=Path, default=DEFAULT_DIR,
                        help='Frozen description-level sample and reports (see tag_evaluation.py)')
    parser.add_argument('--labels', nargs='+', default=[], help='evaluate: NAME=PATH for each reviewer CSV')
    parser.add_argument('--adjudication', type=Path, help='evaluate: completed adjudication CSV')
    parser.add_argument('--split', choices=SPLITS, default='dev', help='evaluate: dev, holdout or all')
    parser.add_argument('--head', type=int, default=100, help='sample: most frequent descriptions (census)')
    parser.add_argument('--tail', type=int, default=100, help='sample: random draw from the remaining descriptions')
    parser.add_argument('--seed', type=int, default=882)
    parser.add_argument('--license-number')
    parser.add_argument('--after-license', default='')
    parser.add_argument('--all', action='store_true', help='Process all establishments for feature generation')
    parser.add_argument('--as-of', type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    args = parser.parse_args()
    if not 1 <= args.limit <= 500:
        parser.error('limit must be 1..500')
    if args.all and args.license_number:
        parser.error('Choose all establishments or one license')
    w = Warehouse()
    source = f'`{w.marts}.fct_violations`'
    if args.job == 'sample':
        descriptions = w.rows(f'''SELECT violation_description, COUNT(*) AS n
            FROM {source} WHERE NULLIF(TRIM(violation_description),'') IS NOT NULL GROUP BY 1''')
        population = description_population(descriptions)
        items, strata = draw_sample(population, args.head, args.tail, args.seed)
        meta = write_sample(args.sample_dir, items, strata, seed=args.seed,
                            source={'kind': 'bigquery', 'table': f'{w.marts}.fct_violations', 'queried_at':
                                    datetime.now(timezone.utc).isoformat()})
        write_calibration(args.sample_dir, draw_calibration(population, items, seed=args.seed))
        print(f"{len(items)} of {meta['population']['descriptions']} normalized descriptions sampled; "
              f"send reviewers {args.sample_dir / 'labels_template.csv'} only")
        return
    if args.job == 'profile':
        descriptions = description_counts(w)
        distinct = distinct_descriptions(descriptions)
        print(json.dumps(dict(nonblank_rows=sum(r['n'] for r in descriptions),
                              distinct_raw=len(descriptions), distinct_normalized=len(distinct)), indent=2))
        return
    client = configured_client('tagging')
    if args.job == 'tag':
        result = tag_pending(w, client, args.limit)
        print(f"{result['descriptions'] - result['pending']}/{result['descriptions']} normalized descriptions tagged")
        return
    if args.job == 'features':
        build_features(w, client, args.as_of, args.limit, args.after_license, args.license_number, args.all)
        return
    version = tag_version(client)
    lookup = cached_tags(w, version)
    if args.job == 'evaluate':
        if not args.labels:
            parser.error('evaluate needs --labels NAME=PATH [NAME=PATH]')
        predictions = {key: {'theme': row['theme'], 'reason': row['reason']} for key, row in lookup.items()}
        report = run_evaluation(args.sample_dir, args.labels, predictions,
                                {**version, 'prompt_sha256': PROMPT_HASH, 'source': f'{w.output}.{TAG_TABLE}'},
                                split=args.split, adjudication_path=args.adjudication,
                                override_keys=OVERRIDES)
        print('\n'.join(summary_lines(report)))


if __name__ == '__main__':
    main()
