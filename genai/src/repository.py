"""Local CSV/SQLite adapter. Replace this boundary when mart tables are ready."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from contracts import canonicalize_description, parse_date

ADMIN_CODES = {"HE_NotReq", "HE_OutBus", "DATAERR", "HE_Misc", "HE_Hold", "Closed"}
ENFORCEMENT = {"HE_Hearing", "HE_TSOP", "HE_Closure", "HE_VolClos"}


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def clean(value):
    text = (value or "").strip()
    return None if not text or text.lower() in ("nan", "nat", "null") else text


class Repository:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS restaurants(
                    license_number TEXT PRIMARY KEY,business_name TEXT,address TEXT,city TEXT,
                    inspection_count INTEGER,last_inspection_date TEXT);
                CREATE TABLE IF NOT EXISTS inspections(
                    inspection_id TEXT PRIMARY KEY,license_number TEXT,inspection_date TEXT,
                    result_code TEXT,result_codes TEXT,result_fail INTEGER,n_critical INTEGER,
                    n_violations INTEGER,license_category TEXT,is_routine INTEGER,had_enforcement INTEGER);
                CREATE INDEX IF NOT EXISTS ix_inspection_license_date ON inspections(license_number,inspection_date);
                CREATE TABLE IF NOT EXISTS violations(
                    violation_id TEXT PRIMARY KEY,inspection_id TEXT,license_number TEXT,
                    violation_description TEXT,description_key TEXT,inspector_comments TEXT,
                    violation_status TEXT,violation_level TEXT,fda_severity TEXT,violation_code TEXT,
                    source_row_id TEXT,violation_at TEXT);
                CREATE INDEX IF NOT EXISTS ix_violation_inspection ON violations(inspection_id);
                CREATE INDEX IF NOT EXISTS ix_violation_license ON violations(license_number);
                CREATE INDEX IF NOT EXISTS ix_violation_description ON violations(description_key);
                CREATE TABLE IF NOT EXISTS tags(
                    tag_key TEXT PRIMARY KEY,description_key TEXT,provider TEXT,model TEXT,
                    prompt_version TEXT,theme TEXT,result_json TEXT,created_at TEXT);
                CREATE INDEX IF NOT EXISTS ix_tag_version ON tags(provider,model,prompt_version,description_key);
                CREATE TABLE IF NOT EXISTS summaries(
                    summary_id TEXT PRIMARY KEY,license_number TEXT,as_of TEXT,source_hash TEXT,
                    review_status TEXT,result_json TEXT,evidence_json TEXT,created_at TEXT);
                CREATE INDEX IF NOT EXISTS ix_summary_restaurant ON summaries(license_number,as_of,created_at);
                CREATE TABLE IF NOT EXISTS claims(
                    claim_id TEXT PRIMARY KEY,summary_id TEXT,text TEXT,evidence_json TEXT,
                    review_status TEXT,reviewer TEXT,note TEXT,reviewed_at TEXT);
                CREATE TABLE IF NOT EXISTS claim_reviews(
                    review_id INTEGER PRIMARY KEY AUTOINCREMENT,claim_id TEXT,decision TEXT,
                    reviewer TEXT,note TEXT,created_at TEXT);
                CREATE TABLE IF NOT EXISTS experiments(
                    experiment_id TEXT PRIMARY KEY,result_json TEXT,created_at TEXT);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=60)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def metadata(self):
        with self.connect() as db:
            return {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT * FROM metadata")}

    def index_csv(self, path, progress=lambda *args: None):
        """Rebuild source snapshot transactionally; retain generated artifacts/reviews."""
        path = Path(path).resolve()
        events = {}
        source_hash = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                source_hash.update(block)
        fingerprint = source_hash.hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for table in ("violations", "inspections", "restaurants"):
                db.execute(f"DELETE FROM {table}")
            batch = []
            read_count = 0
            with path.open(newline="", encoding="utf-8-sig") as stream:
                reader = csv.DictReader(stream)
                required = {"licenseno", "resultdttm", "violdesc", "comments", "result"}
                if not required.issubset(reader.fieldnames or []):
                    raise ValueError("Inspection CSV is missing required source columns")
                for line, raw in enumerate(reader, 2):
                    read_count += 1
                    license_number = clean(raw.get("licenseno"))
                    timestamp = clean(raw.get("resultdttm"))
                    result_code = clean(raw.get("result"))
                    if not license_number or not timestamp or result_code in ADMIN_CODES:
                        continue
                    try:
                        normalized_timestamp = timestamp.replace("Z", "+00:00")
                        normalized_timestamp = re.sub(r"([+-]\d{2})$", r"\1:00", normalized_timestamp)
                        inspected_at = datetime.fromisoformat(normalized_timestamp)
                        if inspected_at.tzinfo is None:
                            inspected_at = inspected_at.replace(tzinfo=timezone.utc)
                        inspection_date = inspected_at.astimezone(timezone.utc).date().isoformat()
                    except ValueError:
                        continue
                    inspection_id = "local-i-" + digest([license_number, inspection_date])[:24]
                    event = events.setdefault(inspection_id, {
                        "inspection_id": inspection_id, "license_number": license_number,
                        "inspection_date": inspection_date, "codes": set(), "latest_at": "",
                    })
                    if result_code:
                        event["codes"].add(result_code)
                    sort_key = inspected_at.isoformat()
                    if sort_key >= event["latest_at"]:
                        event.update(
                            latest_at=sort_key, business_name=clean(raw.get("businessname")) or "Unnamed establishment",
                            address=clean(raw.get("address")) or "", city=clean(raw.get("city")) or "",
                            license_category=clean(raw.get("licensecat")) or "Unknown",
                        )
                    description = clean(raw.get("violdesc"))
                    comments = clean(raw.get("comments"))
                    code = clean(raw.get("violation"))
                    level = clean(raw.get("viol_level"))
                    if not any((description, comments, code, level)):
                        continue
                    # Content identity in this CSV snapshot, not a claimed durable city violation ID.
                    violation_id = "local-v-" + digest([
                        license_number, timestamp, code, description, raw.get("violdttm"), comments,
                        raw.get("viol_status"), level,
                    ])[:32]
                    fda_severity = None
                    if code and code.startswith("M-"):
                        fda_severity = "M"
                    elif code and code.rsplit("-", 1)[-1] in ("P", "PF", "C"):
                        fda_severity = code.rsplit("-", 1)[-1]
                    batch.append((
                        violation_id, inspection_id, license_number, description,
                        canonicalize_description(description) if description else None,
                        comments, clean(raw.get("viol_status")), level, fda_severity, code,
                        f"csv-record:{line}", clean(raw.get("violdttm")),
                    ))
                    if len(batch) >= 2000:
                        db.executemany("INSERT OR IGNORE INTO violations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", batch)
                        batch.clear()
                        progress(read_count, 0, f"Reading source records: {read_count:,}")
            if batch:
                db.executemany("INSERT OR IGNORE INTO violations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", batch)
            if not events:
                raise ValueError("No usable inspections found; source index was not replaced")
            stats = {
                row["inspection_id"]: row for row in db.execute("""
                    SELECT inspection_id,
                      SUM(CASE WHEN violation_level='***' THEN 1 ELSE 0 END) n_critical,
                      SUM(CASE WHEN violation_level IN ('*','**','***') THEN 1 ELSE 0 END) n_violations
                    FROM violations GROUP BY inspection_id
                """)
            }
            by_license = defaultdict(list)
            for event in events.values():
                stat = stats.get(event["inspection_id"])
                event["n_critical"] = int(stat["n_critical"]) if stat is not None else 0
                event["n_violations"] = int(stat["n_violations"]) if stat is not None else 0
                event["result_fail"] = any("fail" in c.lower() for c in event["codes"])
                by_license[event["license_number"]].append(event)
            event_rows = []
            restaurant_rows = []
            for license_number, history in by_license.items():
                history.sort(key=lambda e: e["inspection_date"])
                previous = None
                for event in history:
                    gap = (parse_date(event["inspection_date"], "date") - parse_date(previous["inspection_date"], "date")).days if previous else None
                    followup = previous is not None and (previous["result_fail"] or previous["n_critical"] > 0) and gap <= 30
                    codes = sorted(event["codes"])
                    event_rows.append((
                        event["inspection_id"], license_number, event["inspection_date"],
                        codes[0] if len(codes) == 1 else ("Mixed" if codes else None),
                        json.dumps(codes), int(event["result_fail"]), event["n_critical"],
                        event["n_violations"], event["license_category"], int(not followup),
                        int(any(code in ENFORCEMENT for code in codes)),
                    ))
                    previous = event
                latest = history[-1]
                restaurant_rows.append((
                    license_number, latest["business_name"], latest["address"], latest["city"],
                    len(history), latest["inspection_date"],
                ))
            db.executemany("INSERT INTO inspections VALUES(?,?,?,?,?,?,?,?,?,?,?)", event_rows)
            db.executemany("INSERT INTO restaurants VALUES(?,?,?,?,?,?)", restaurant_rows)
            metadata = {
                "data_ready": True, "source_path": str(path), "source_sha256": fingerprint,
                "source_updated_at": now(), "raw_rows": read_count,
                "source_latest_inspection": max((e["inspection_date"] for e in events.values()), default=None),
                "time_basis": "source snapshot; UTC inspection date; no historical revision reconstruction",
            }
            db.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                           [(key, json.dumps(value)) for key, value in metadata.items()])
        progress(read_count, read_count, f"Indexed {len(restaurant_rows):,} establishments and {len(event_rows):,} inspections")
        return self.status()

    def status(self):
        meta = self.metadata()
        with self.connect() as db:
            for table in ("restaurants", "inspections", "violations"):
                meta[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            meta["total_descriptions"] = db.execute("SELECT COUNT(DISTINCT description_key) FROM violations WHERE description_key IS NOT NULL").fetchone()[0]
        meta.setdefault("data_ready", False)
        return meta

    def search(self, query="", limit=30):
        query = query.strip()
        limit = min(max(int(limit), 1), 100)
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM restaurants WHERE business_name LIKE ? OR address LIKE ? OR license_number=?
                ORDER BY CASE WHEN license_number=? THEN 0 ELSE 1 END, business_name LIMIT ?
            """, (f"%{query}%", f"%{query}%", query, query, limit))]

    def history(self, license_number):
        with self.connect() as db:
            restaurant = db.execute("SELECT * FROM restaurants WHERE license_number=?", (license_number,)).fetchone()
            if restaurant is None:
                raise LookupError("Restaurant not found")
            inspections = []
            for row in db.execute("SELECT * FROM inspections WHERE license_number=? ORDER BY inspection_date", (license_number,)):
                event = dict(row)
                event["result_fail"] = bool(event["result_fail"])
                event["is_routine"] = bool(event["is_routine"])
                event["result_codes"] = json.loads(event["result_codes"])
                event["violations_complete"] = True
                inspections.append(event)
            violations = [dict(row) for row in db.execute(
                "SELECT * FROM violations WHERE license_number=? ORDER BY inspection_id,violation_id", (license_number,),
            )]
        return dict(restaurant), inspections, violations

    def routine_inspections(self, since="2020-01-01"):
        """Return routine-proxy target events; sampling belongs to the workflow."""
        since = parse_date(since, "since").isoformat()
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM inspections WHERE is_routine=1 AND inspection_date>=?
                ORDER BY inspection_date,inspection_id
            """, (since,))]

    def tags(self, version):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT result_json FROM tags WHERE provider=? AND model=? AND prompt_version=?",
                (version["provider"], version["model"], version["prompt_version"]),
            )]

    def tag_status(self, version):
        with self.connect() as db:
            rows = list(db.execute("""
                SELECT t.theme,COUNT(DISTINCT t.description_key) n FROM tags t
                JOIN (SELECT DISTINCT description_key FROM violations) v USING(description_key)
                WHERE provider=? AND model=? AND prompt_version=? GROUP BY t.theme
            """, (version["provider"], version["model"], version["prompt_version"])))
        return {"tagged_descriptions": sum(r["n"] for r in rows),
                "theme_counts": {r["theme"]: r["n"] for r in rows}}

    def descriptions_to_tag(self, version, limit):
        with self.connect() as db:
            return [row[0] for row in db.execute("""
                SELECT MIN(v.violation_description) description FROM violations v
                LEFT JOIN tags t ON v.description_key=t.description_key
                  AND t.provider=? AND t.model=? AND t.prompt_version=?
                WHERE v.description_key IS NOT NULL AND t.tag_key IS NULL
                GROUP BY v.description_key ORDER BY COUNT(*) DESC, v.description_key LIMIT ?
            """, (version["provider"], version["model"], version["prompt_version"], -1 if limit is None else limit))]

    def save_tag(self, result):
        from tag_violations import validate_tagging_result
        if result.get("status") != "ok" or result.get("provider") in ("mock", "offline_fixture"):
            raise ValueError("Only actual successful model outputs may enter the live tag store")
        validate_tagging_result({"theme": result.get("theme"), "reason": result.get("reason")})
        if not all(isinstance(result.get(k), str) and result[k].strip()
                   for k in ("provider", "model", "prompt_version")):
            raise ValueError("Tag provider/model/prompt_version are required")
        key = canonicalize_description(result["violation_description"])
        tag_key = digest([key, result["provider"], result["model"], result["prompt_version"]])
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO tags VALUES(?,?,?,?,?,?,?,?)", (
                tag_key, key, result["provider"], result["model"], result["prompt_version"],
                result["theme"], json.dumps(result, ensure_ascii=False), now(),
            ))

    def save_summary(self, result, bundle):
        from generate_summaries import (
            PROMPT_VERSION,
            validate_generated_summary_result,
            validate_summary_result,
        )
        if result.get("status") != "ok" or result.get("provider") in ("mock", "offline_fixture"):
            raise ValueError("Only an actual generated draft can be persisted as a live summary")
        validate = (validate_generated_summary_result if result.get("prompt_version") == PROMPT_VERSION
                    else validate_summary_result)
        cleaned = validate({"claims": result.get("claims")}, bundle)
        if result.get("source_hash") != bundle["source_hash"]:
            raise ValueError("Generated result and stored evidence source_hash differ")
        result = {**result, **cleaned}
        summary_id = digest([bundle["source_hash"], result["provider"], result["model"],
                             result["prompt_version"], result["claims"]])[:28]
        with self.connect() as db:
            exists = db.execute("SELECT summary_id FROM summaries WHERE summary_id=?", (summary_id,)).fetchone()
            if exists is None:
                db.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?,?,?)", (
                    summary_id, bundle["license_number"], bundle["as_of"], bundle["source_hash"],
                    "pending", json.dumps(result, ensure_ascii=False),
                    json.dumps(bundle, ensure_ascii=False), now(),
                ))
                for n, claim in enumerate(result["claims"]):
                    db.execute("INSERT INTO claims VALUES(?,?,?,?,?,?,?,?)", (
                        f"{summary_id}-{n}", summary_id, claim["text"],
                        json.dumps(claim["evidence"], ensure_ascii=False), "pending", None, None, None,
                    ))
        return self.summary_by_id(summary_id)

    def summary_by_id(self, summary_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM summaries WHERE summary_id=?", (summary_id,)).fetchone()
            if row is None:
                return None
            result = json.loads(row["result_json"])
            result.update(summary_id=summary_id, as_of=row["as_of"], review_status=row["review_status"],
                          created_at=row["created_at"])
            result["claims"] = [
                {**dict(c), "evidence": json.loads(c["evidence_json"])}
                for c in db.execute("SELECT * FROM claims WHERE summary_id=? ORDER BY rowid", (summary_id,))
            ]
            for claim in result["claims"]:
                claim.pop("evidence_json", None)
            result["evidence_snapshot"] = json.loads(row["evidence_json"])
        return result

    def latest_summary(self, license_number, as_of):
        with self.connect() as db:
            row = db.execute("""
                SELECT summary_id FROM summaries WHERE license_number=? AND as_of=?
                ORDER BY created_at DESC LIMIT 1
            """, (license_number, as_of)).fetchone()
        return self.summary_by_id(row[0]) if row else None

    def summary_for_claim(self, claim_id):
        with self.connect() as db:
            row = db.execute("SELECT summary_id FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
        if row is None:
            raise LookupError("Claim not found")
        return self.summary_by_id(row["summary_id"])

    def review_claim(self, claim_id, decision, reviewer, note=""):
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be approved or rejected")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("Reviewer name is required")
        if not isinstance(note, str) or len(note) > 4000:
            raise ValueError("Review note must be text up to 4000 characters")
        with self.connect() as db:
            claim = db.execute("SELECT summary_id FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
            if claim is None:
                raise LookupError("Claim not found")
            db.execute("UPDATE claims SET review_status=?,reviewer=?,note=?,reviewed_at=? WHERE claim_id=?",
                       (decision, reviewer.strip(), note, now(), claim_id))
            db.execute("INSERT INTO claim_reviews(claim_id,decision,reviewer,note,created_at) VALUES(?,?,?,?,?)",
                       (claim_id, decision, reviewer.strip(), note, now()))
            states = [r[0] for r in db.execute("SELECT review_status FROM claims WHERE summary_id=?", (claim[0],))]
            status = "rejected" if "rejected" in states else ("approved" if states and all(s == "approved" for s in states) else "pending")
            db.execute("UPDATE summaries SET review_status=? WHERE summary_id=?", (status, claim[0]))
        return self.summary_by_id(claim[0])

    def save_experiment(self, result):
        experiment_id = digest(result)[:24]
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO experiments VALUES(?,?,?)",
                       (experiment_id, json.dumps(result, ensure_ascii=False), now()))
        return experiment_id
