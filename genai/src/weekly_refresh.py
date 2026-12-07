"""Weekly GenAI refresh: theme tags -> theme features -> restaurant summaries -> check.

The Airflow DAG `genai_weekly_refresh` runs these steps one task at a time. The same steps
can be run by hand:

    python src/weekly_refresh.py --as-of 2026-12-07 [--max-new-tags 100] [--skip-summaries]

1. Tag new descriptions. Only descriptions with no tag under the current version reach the
   model; normally there are none.
2. Rebuild point-in-time theme features for every routine inspection before `as_of`.
3. Re-check restaurants that already have a summary. Unchanged history makes no model call.
   New evidence yields a new summary that waits for a person to approve it.
4. Check the outputs: every description has a tag, every routine inspection before `as_of`
   has a feature row. Fails loudly otherwise.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone

from build_theme_features import FEATURE_SCHEMA_VERSION
from tagging_job import (
    PROMPT_HASH,
    build_features,
    cached_tags,
    description_counts,
    distinct_descriptions,
    tag_version,
)

FEATURE_TABLE = 'historical_theme_features'
SUMMARY_TABLE = 'restaurant_summaries'


def check_outputs(w, client, as_of):
    """Return a report with a list of problems; an empty list means the refresh is complete."""
    version = tag_version(client)
    distinct = distinct_descriptions(description_counts(w))
    tags = cached_tags(w, version)
    missing_tags = sorted(key for key in distinct if key not in tags)
    report = {'descriptions': len(distinct), 'missing_tags': len(missing_tags), 'problems': []}
    if missing_tags:
        report['problems'].append(f'{len(missing_tags)} of {len(distinct)} descriptions have no tag, '
                                  f'e.g. {missing_tags[0]!r}')
    if not w.table_exists(FEATURE_TABLE):
        report['problems'].append(f'{w.output}.{FEATURE_TABLE} does not exist')
    else:
        row = w.rows(f'''SELECT COUNT(*) AS routine_inspections, COUNTIF(f.inspection_id IS NULL) AS missing_features
            FROM `{w.marts}.fct_inspections` i
            LEFT JOIN (SELECT DISTINCT inspection_id FROM `{w.output}.{FEATURE_TABLE}`
                       WHERE provider=@provider AND model=@model AND prompt_version=@prompt_version
                         AND prompt_sha256=@prompt_sha256 AND feature_schema_version=@schema) f
              ON CAST(i.inspection_id AS STRING) = f.inspection_id
            WHERE i.is_routine AND i.inspection_date < @as_of''',
            **version, prompt_sha256=PROMPT_HASH, schema=FEATURE_SCHEMA_VERSION, as_of=as_of)[0]
        report.update(routine_inspections=row['routine_inspections'], missing_features=row['missing_features'])
        if not row['routine_inspections']:
            report['problems'].append('the marts have no routine inspections before as_of')
        elif row['missing_features']:
            report['problems'].append(f"{row['missing_features']} routine inspections have no theme features")
    if w.table_exists(SUMMARY_TABLE):
        report['summaries_by_status'] = {r['review_status']: r['n'] for r in w.rows(
            f'SELECT review_status, COUNT(*) AS n FROM `{w.output}.{SUMMARY_TABLE}` GROUP BY 1 ORDER BY 1')}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--as-of', type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument('--max-new-tags', type=int, default=100)
    parser.add_argument('--skip-summaries', action='store_true')
    args = parser.parse_args()

    from llm_client import configured_client
    from summary_job import refresh_existing
    from tagging_job import tag_pending
    from warehouse import Warehouse

    w = Warehouse()
    tagging = configured_client('tagging')
    print('tags:', json.dumps(tag_pending(w, tagging, args.max_new_tags)))
    print('feature rows:', build_features(w, tagging, args.as_of))
    summary_client = configured_client('summary')
    if args.skip_summaries:
        print('summaries: skipped')
    elif not summary_client.live_enabled:
        # Without a live model a changed history would be stored as generation_failed; leave summaries as they are.
        print('summaries: skipped, live model calls are not enabled')
    else:
        print('summaries:', json.dumps(refresh_existing(w, summary_client, args.as_of)))
    report = check_outputs(w, tagging, args.as_of)
    print(json.dumps(report, indent=2))
    if report['problems']:
        raise SystemExit('GenAI refresh incomplete: ' + '; '.join(report['problems']))


if __name__ == '__main__':
    main()
