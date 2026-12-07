"""BigQuery adapter for dbt mart inputs and versioned GenAI outputs."""
import os
import re
from collections import Counter
from datetime import date, datetime
from uuid import uuid4


def dataset(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*\.[A-Za-z_][A-Za-z0-9_]*", value or ""):
        raise ValueError("Expected a fully qualified project.dataset")
    return value


def iso(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def reconcile(inspections, violations):
    """Compare severity counts at mart grain; retain non-severity detail rows."""
    ids = {r["inspection_id"] for r in inspections}
    if len(ids) != len(inspections):
        raise ValueError("Duplicate inspection IDs")
    if len({r["violation_id"] for r in violations}) != len(violations):
        raise ValueError("Duplicate violation IDs")
    if any(r["inspection_id"] not in ids for r in violations):
        raise ValueError("Orphan violation")
    counts = Counter((v["inspection_id"], v.get("violation_level")) for v in violations)
    for i in inspections:
        severity = sum(counts[i["inspection_id"], level] for level in ("*", "**", "***"))
        # n_violations counts only the three severity categories, not all details.
        i["violations_complete"] = (
            severity == i["n_violations"] and counts[i["inspection_id"], "***"] == i["n_critical"]
            and counts[i["inspection_id"], "**"] == i["n_major"]
            and counts[i["inspection_id"], "*"] == i["n_minor"]
        )
    return inspections, violations


class Warehouse:

    def __init__(self, client=None):
        """client: an existing BigQuery client (e.g. built from Airflow's Google connection).
        Without one, a client is created from GCP_PROJECT_ID and default credentials."""
        from google.cloud import bigquery
        self.bq = bigquery
        self.marts = dataset(os.environ['GENAI_MARTS'])
        self.output = dataset(os.environ['GENAI_OUTPUT_DATASET'])
        if self.marts == self.output:
            raise ValueError('GenAI output must be a separate dataset')
        self.client = client or bigquery.Client(project=os.environ['GCP_PROJECT_ID'], location=os.getenv('BQ_LOCATION', 'US'))
        self.max_bytes = int(os.getenv('GENAI_MAX_BYTES', '5000000000'))

    def query(self, sql, **params):
        p = [
            self.bq.ArrayQueryParameter(k, 'STRING', v) if isinstance(v, list)
            else self.bq.ScalarQueryParameter(k, 'INT64' if isinstance(v, int) else 'DATE' if isinstance(v, date) else 'STRING', v)
            for k, v in params.items()
        ]
        config = self.bq.QueryJobConfig(query_parameters=p, maximum_bytes_billed=self.max_bytes)
        return self.client.query(sql, job_config=config).result()

    def rows(self, sql, **params):
        return [{k: iso(v) for k, v in dict(r).items()} for r in self.query(sql, **params)]

    def table_exists(self, name):
        from google.api_core.exceptions import NotFound
        try:
            self.client.get_table(f'{self.output}.{name}')
            return True
        except NotFound:
            return False

    def upsert(self, name, rows, keys, *, update=True, types=None):
        """Stage validated rows, then merge by the documented logical key."""
        if name not in {'violation_theme_tags', 'restaurant_summaries', 'historical_theme_features'}:
            raise ValueError('Unsupported output table')
        if not rows:
            return
        columns = tuple(rows[0])
        if any((set(r) != set(columns) for r in rows)):
            raise ValueError('Inconsistent output schema')
        if any(not isinstance(r[k], str) or not r[k].strip() for r in rows for k in keys):
            raise ValueError('Output keys must be nonblank strings')
        if len({tuple(r[k] for k in keys) for r in rows}) != len(rows):
            raise ValueError('Duplicate output keys')
        schema = [self.bq.SchemaField(c, (types or {}).get(c, 'STRING')) for c in columns]
        target = f'{self.output}.{name}'
        self.client.create_table(self.bq.Table(target, schema=schema), exists_ok=True)
        actual = self.client.get_table(target)
        if {f.name: f.field_type for f in actual.schema} != {f.name: f.field_type for f in schema}:
            raise ValueError(f"Existing table schema differs from the GenAI contract: {target}")
        stage = f'{self.output}._stage_{uuid4().hex}'
        try:
            self.client.load_table_from_json(rows, stage, job_config=self.bq.LoadJobConfig(schema=schema)).result()
            on = ' AND '.join((f'T.{k}=S.{k}' for k in keys))
            assignments = ', '.join((f'{c}=S.{c}' for c in columns if c not in keys))
            matched = f'WHEN MATCHED THEN UPDATE SET {assignments}' if update else ''
            self.query(f"MERGE `{target}` T USING `{stage}` S ON {on} {matched} WHEN NOT MATCHED THEN INSERT ({', '.join(columns)}) VALUES ({', '.join(('S.' + c for c in columns))})")
        finally:
            self.client.delete_table(stage, not_found_ok=True)

    def establishments(self, limit, after="", license_number=None):
        clause = "CAST(license_number AS STRING)=@license" if license_number else "CAST(license_number AS STRING)>@license"
        return self.rows(f"""SELECT CAST(license_number AS STRING) AS license_number, business_name
            FROM `{self.marts}.dim_establishment` WHERE {clause}
            ORDER BY license_number LIMIT @n""", license=license_number or after, n=limit)

    def history(self, licenses, cutoff):
        inspections = self.rows(f"""SELECT CAST(inspection_id AS STRING) AS inspection_id,
            CAST(license_number AS STRING) AS license_number, inspection_date, result_code,
            result_fail, n_violations, n_critical, n_major, n_minor, is_routine
            FROM `{self.marts}.fct_inspections`
            WHERE CAST(license_number AS STRING) IN UNNEST(@licenses) AND inspection_date < @cutoff
            ORDER BY license_number, inspection_date""", licenses=licenses, cutoff=cutoff)
        violations = self.rows(f"""SELECT CAST(violation_id AS STRING) AS violation_id,
            CAST(inspection_id AS STRING) AS inspection_id, CAST(license_number AS STRING) AS license_number,
            inspection_date, violation_description, inspector_comments, violation_status, violation_level,
            CAST(fda_severity AS STRING) AS fda_severity, CAST(violation_code AS STRING) AS violation_code,
            violation_code_system, CAST(violation_at AS STRING) AS violation_at,
            CAST(source_row_id AS STRING) AS source_row_id
            FROM `{self.marts}.fct_violations`
            WHERE CAST(license_number AS STRING) IN UNNEST(@licenses) AND inspection_date < @cutoff""",
            licenses=licenses, cutoff=cutoff)
        return reconcile(inspections, violations)
