# Generative AI

Owner: **Irene (Yihui Tang)** | Backup: **Yanlun** — see [TEAM.md](../TEAM.md).

This folder covers violation-theme tagging and short, factual summaries of Boston restaurant inspection history. The outputs can also support the ML model and app.

## Plan

- **Phase 1 — Data review:** Review raw inspection text and identify the fields needed for GenAI. Check relevant categories in the Legacy and New 311 datasets and share input requirements with the dbt team.
- **Phase 2 — GenAI preparation:** Explore and test possible violation-theme mappings using real inspection descriptions. Coordinate with the ML team on how the tags could be used later.
- **Phase 3 — GenAI implementation:** Tag distinct violation descriptions and cache results to control costs. Evaluate the tags against a hand-labeled sample (~200 records), generate grounded restaurant summaries, and write outputs to BigQuery for downstream use.

## Files

- [inspection_variable_review.md](inspection_variable_review.md) — Phase 1 findings and input requirements.
- [sql/profile_raw_sources.sql](sql/profile_raw_sources.sql) — Read-only BigQuery queries used for data profiling.
- `prompts/` — Versioned LLM prompts. The generators read these files directly.
- `src/` — Shared domain modules, the local explorer and the BigQuery jobs (see below).
- `web/`, `examples/` — Local explorer front end and a small fictional CSV for a first run.
- `tests/` — Synthetic regression tests (no credentials, network or BigQuery needed).
- [LOCAL_EXPLORER.md](LOCAL_EXPLORER.md) — Teammate handoff guide for the local SQLite explorer (Chinese).
- [tag_labeling_guide.md](tag_labeling_guide.md) — Theme definitions and the human labeling procedure for #27 (draft until the team agrees).

## Two ways to run the same logic

| | Local explorer | Warehouse jobs |
|---|---|---|
| Purpose | Development, demos, inspecting evidence and reviewing claims sentence by sentence | Team pipeline on the dbt marts; outputs for ML and the Streamlit app |
| Data | Inspection CSV indexed into SQLite (`repository.py`) | `fct_inspections`, `fct_violations`, `dim_establishment` in BigQuery (`warehouse.py`) |
| Entry points | `app.py`, `pipeline.py` | `tagging_job.py`, `summary_job.py` |
| Outputs | `genai/outputs/*.sqlite` (not committed) | Separate GenAI BigQuery dataset |

Both paths call the same domain modules: `contracts.py`, `tag_violations.py`, `build_theme_features.py`, `prepare_summary_history.py` and `generate_summaries.py`. `compare_ml.py` provides a local before/after logistic comparison; the ML workstream owns the official MLflow experiment. Model access is selected with `LLM_PROVIDER`: `mock` (no generation), `vertex` (google-genai SDK on Vertex AI with Pydantic response schemas, as in the course notebooks) or `gemini` (REST with `GEMINI_API_KEY`). Both paths support `vertex` and `gemini`; `mock` never produces tags or summaries.

Tasks are tracked in GitHub Issues: [Phase 1 variable review (#37)](https://github.com/kaihungtran/ba882-boston-inspections/issues/37), [LLM violation theme tagging (#27)](https://github.com/kaihungtran/ba882-boston-inspections/issues/27), and [restaurant summaries (#28)](https://github.com/kaihungtran/ba882-boston-inspections/issues/28). ML integration is coordinated with the ML team under [Issue #29](https://github.com/kaihungtran/ba882-boston-inspections/issues/29).

## Warehouse integration

The domain modules define a shared inspection history contract, theme taxonomy, versioned generation and point-in-time feature semantics. The warehouse adapter and job entry points use those modules for the dbt pipeline. The adapter targets the model definitions in `dbt/13-marts` (`ea36ebb15b569cf330a381b8f16ada5a52e605ab`):

| Input | Grain and relevant fields |
|---|---|
| `fct_inspections` | One row per license/date; `inspection_id`, `inspection_date`, `result_code`, `result_fail`, `n_violations`, `n_critical`, `n_major`, `n_minor`, `is_routine` |
| `fct_violations` | One row per violation; `violation_id`, `inspection_id`, `license_number`, violation description, inspector comments, severity and source fields |
| `dim_establishment` | One row per license; `license_number`, `business_name` |

The marts must be materialized and tested before running these jobs. The deployed dataset names are environment configuration, not hard-coded logical dbt names. The adapter reads marts without modifying them and publishes generated data only to a separate team-approved dataset. IDs are converted to strings without changing their identity. `n_violations` counts only `*`, `**` and `***` severity rows. Reconciliation compares those severity counts, retains non-severity detail rows and marks inconsistent histories incomplete. This check describes consistency of the loaded mart records; it does not prove all source records were captured.

### Configuration

Run from the repository root using Python 3.11 or newer:

```bash
python -m pip install -r genai/requirements.txt
gcloud auth application-default login
# Configure the job's environment using genai/.env.example.
(cd genai && python -m unittest discover -s tests -v)
python genai/src/tagging_job.py profile
```

The execution identity needs BigQuery job access, read access to the mart dataset, write access to the separate output dataset, and Vertex AI model access when using the Vertex provider. The output dataset must already exist. Select the team-approved available model with `LLM_MODEL`. The SDK provider (`LLM_PROVIDER=vertex`) uses Application Default Credentials and Pydantic response schemas. The existing Gemini REST provider (`LLM_PROVIDER=gemini`) is also supported with `GEMINI_API_KEY`. Both paths use the domain modules' original exact-field and evidence validators. The mock provider is not a prediction source. `ALLOW_LIVE_LLM_CALLS=1` is required for live generation; set it only when authorized to incur charges. For the warehouse jobs, set environment variables in the shell or scheduler; those scripts do not load `.env`. The local explorer loads `genai/.env`.

Each query has a configurable maximum bytes-billed limit. A per-query cap is not a total job budget. Run bounded batches and coordinate cost and refresh cadence with the team. Do not run concurrent writers or run against marts while a refresh is in progress. Staging tables are dropped after merges. Existing output tables with incompatible schemas are rejected; coordinate any migration with the warehouse owner. Do not commit credentials, raw evidence exports, review files or generated data.

### In BigQuery (2026-12-07)

Output dataset: `ba882-team10-inspections.genai`. Input: the shared `marts` (dbt prod build of 2026-12-06). Tag version: `gemini` / `gemini-3.1-flash-lite` / `tagging_v2`, prompt fingerprint `8b5274e6`. This is the version scored in the #27 evaluation.

| Table | Rows | How it was filled |
|---|---|---|
| `violation_theme_tags` | 454, one per normalized description; all 454 descriptions in `marts.fct_violations` are covered | `import_local_tags.py` copied the evaluated local tags. No model calls. Scoring the frozen sample against this table reproduces the local result, item for item |
| `historical_theme_features` | 121,689, one per routine inspection before 2026-12-07 | `tagging_job.py features --all --limit 500 --as-of 2026-12-07` |
| `restaurant_summaries` | not created yet | see #28 below |

```bash
# Environment: GCP_PROJECT_ID, GENAI_MARTS=<project>.marts, GENAI_OUTPUT_DATASET=<project>.genai,
# LLM_PROVIDER=gemini, LLM_MODEL=gemini-3.1-flash-lite
python genai/src/import_local_tags.py --expect-prompt-sha256 8b5274e6 --dry-run   # then without --dry-run
python genai/src/tagging_job.py features --all --limit 500 --as-of 2026-12-07
python genai/src/weekly_refresh.py --as-of 2026-12-07   # the scheduled steps by hand: tags, features, summaries, check
```

**Scheduled refresh.** The DAG `airflow/dags/genai_weekly_refresh.py` runs Mondays at 9:00 New York time: after the 7:30 ingest and before ML scoring at 10:00. Tasks:
1. Tag new descriptions only.
2. Rebuild the features.
3. Re-check restaurants that already have a summary.
4. Check that every description has a tag and every routine inspection has a feature row.

`scripts/sync_genai_to_airflow.sh` copies `genai/src` and `genai/prompts` into `airflow/include/genai/` before `astro dev start` / `astro deploy`. The model is called only for new descriptions and for summarized restaurants whose recent inspections changed. Without `ALLOW_LIVE_LLM_CALLS=1` the summary step is skipped, so that a missing key cannot overwrite stored summaries.

## Violation tagging (#27)

`tag_violations.py` classifies a description into exactly one theme and returns a short evidence-based reason. The active prompt is `prompts/tagging_v2.txt` (`PROMPT_VERSION` in `tag_violations.py`). It encodes [tag_labeling_guide.md](tag_labeling_guide.md), including the decisions recorded on 2026-12-02. `prompts/tagging_v2_overrides.csv` assigns fixed themes to 14 titles whose meaning the text cannot convey, for example "Non-Food Contact Surfaces" (a design section) versus "Nonfood Contact Surfaces (C)" (a cleaning section). Each override records its violation code and the evidence from inspector comments. The tagger returns these themes without calling the model and marks them `source: override`. They cover 148,950 rows, or 17.9% of rows in the local data. The cache fingerprint (`prompt_sha256`) covers the prompt plus the overrides. `tests/test_prompts.py` keeps the guide, the prompt examples and the overrides consistent, and checks that prompt examples are not in the local frozen sample. The original prompt remains in `prompts/tagging_v1_draft.txt`. Never edit a prompt or its overrides after tags exist under that version; add a new version instead, because the local SQLite tag store keys on the version string. Coordinate with the team before processing the full dataset. `tagging_job.py` retrieves distinct nonblank descriptions from `fct_violations`. Normalization uses the shared Python whitespace-collapse and casefold rule in `contracts.py`. Variants of the same normalized description share a cache entry.

```bash
python genai/src/tagging_job.py profile
python genai/src/tagging_job.py tag --limit 20
```

Repeat bounded tagging runs until the reported normalized-description coverage is complete. Each successful classification is merged into BigQuery before moving to the next description. Repeated runs reuse the cache for the selected provider, model, prompt version and prompt hash. Prompt files are the actual instructions used by the generator; change the version when revising a prompt.

### Human evaluation

`tag_evaluation.py` evaluates at the level the model works at: one label per **normalized description**, not per violation row. In the local data, 829,968 nonblank violation rows collapse to 454 descriptions, and the 20 most frequent cover half of the rows. A random 200-row sample would contain only about 87 distinct descriptions, so most of the labels would be repeats.

- **Sample.** The 100 most frequent descriptions are labeled as a census; together they cover 89% of rows. Another 100 are drawn at random (seeded) from the remaining 354. Each stratum is split half `dev` and half `holdout`. The sample is frozen with a hash and cannot be overwritten. `calibration.csv` holds 20 practice descriptions from outside the sample.
- **Labeling.** One reviewer labels all 200 items (decided 2026-12-02), following [tag_labeling_guide.md](tag_labeling_guide.md). Labeling is blind: `labels_template.csv` contains no model answers and no frequencies. Labels are not changed after model answers are seen. The tool also supports a second reviewer, with percent agreement, Cohen's kappa and a blind `adjudication.csv`, but this was not used because of time.
- **Report.** The report gives coverage, accuracy on the sampled descriptions, model-only accuracy without the override items (13 of the 200 sampled descriptions) and accuracy with missing tags counted as wrong. It adds stratified estimates for all descriptions and for all violation rows, per-theme precision, recall and F1, the confusion matrix, accuracy for unsure versus confident labels, and an error CSV with the model's reason and reviewer notes. Every scoring run is appended to `evaluation_log.jsonl`, so looks at the holdout split stay visible.

The marts may not be available yet, so the frozen sample can be drawn from the local explorer database. Labels join on the shared `description_key`, so the same sample and labels can later be scored against the BigQuery tag cache. Run these commands from `genai/`:

```bash
.venv/bin/python src/tag_evaluation.py sample                     # or: python src/tagging_job.py sample (BigQuery)
.venv/bin/python src/tag_evaluation.py evaluate yanlun=outputs/tag-eval/labels/labels_yanlun.csv \
    --split all --provider gemini --model <model>
# BigQuery tag cache instead of SQLite:
python src/tagging_job.py evaluate --labels yanlun=outputs/tag-eval/labels/labels_yanlun.csv --split all
# Optional second reviewer: tag_evaluation.py agreement a=... b=...; then evaluate with --adjudication.
```

Score `dev` first. If the prompt changes after seeing dev results, report `holdout` for the final number. If the prompt was frozen before any model answers on the sample were seen, report `--split all`. No accuracy result is claimed until human labels and the selected live tag output both exist. Examples in the guide come from descriptions outside the sample; keep it that way when copying the guide's rules into a prompt.

`violation_theme_tags` is keyed by `(description_key, provider, model, prompt_version, prompt_sha256)` and contains the representative original description, `theme`, `reason` and generation timestamp (UTC ISO string). The exact Python canonicalization rule is used for feature handoff; do not assume an arbitrary SQL lower/trim expression has identical Unicode semantics. Filter to one agreed tag version. Null and blank descriptions remain untagged.

## Historical theme features (#29)

`build_theme_features.py` consumes the normalized inspection ledger, details, tags and requested prediction cutoffs. Its 24 model columns retain the per-theme inspection count in the previous 90 and 365 days, latest prior inspection indicator, and days since the last occurrence. Counts refer to **inspections containing the theme**, not violation rows. Follow-up visits remain in history; only the warehouse's routine-proxy inspections are selected as training prediction rows. History is strictly earlier than the prediction date. No current target is generated by the feature module. Incomplete histories and missing tags are represented conservatively by null features, not fabricated zero counts; the history and window quality metadata describe coverage. The full local JSON interface remains available through `build_theme_features.py --input ... --output ...`.

```bash
# Bounded validation run; verify coverage and keys before scaling.
python genai/src/tagging_job.py features --limit 10
# Full population, subject to team approval and budget.
python genai/src/tagging_job.py features --all --limit 100
```

The job writes `historical_theme_features` with one row per routine inspection ID and selected tag/feature version. The logical key is `(inspection_id, provider, model, prompt_version, prompt_sha256, feature_schema_version)`. IDs and version fields are strings, `feature_as_of` is a date, latest-inspection indicators and `has_inspection_history` are booleans, other model features are nullable integers, and quality metadata is JSON serialized as strings. Join to the current routine feature mart on inspection ID (cast to string if needed) and date, after selecting one tag/feature version. Old rows whose source inspection is no longer in the routine population must not enter the training join. Rebuild after upstream data changes and validate feature coverage. The inspection-date cutoff does not prove historical availability of later source revisions. Agree on point-in-time assumptions with the ML owner.

The dbt target is an inspection with at least one critical (`***`) violation, not necessarily a failed inspection. The ML workstream owns the production model and the before/after MLflow experiment. Use the same baseline columns, temporal split and evaluation population for the comparison. Provide the selected tag version and coverage report with the handoff; no claim of improvement is made by the feature job.

**Comparison with the production risk model (2026-12-07).** `theme_model_comparison.py` reuses `ml/src/train.py` unchanged: the same `ml_features` table, time split, metrics, and the production model's family and tuned parameters (`risk-v1-20261206`, XGBoost). Only the feature list changes. All comparisons are on the validation year (2024-10-21 to 2025-10-18, 7,150 routine inspections); the test year was not scored. 120,760 of 120,762 training rows have a theme row. Results are in `outputs/theme-comparison/report.json`, and one MLflow run per experiment is logged in `ml/mlruns/mlflow.db`, experiment `theme-features-29`.

| Validation year | PR AUC | ROC AUC | Precision, top 20% |
|---|---|---|---|
| All 30 production features | 0.4255 | 0.7452 | 0.4385 |
| All features + 24 theme features | 0.4254 | 0.7462 | 0.4399 |
| History features only | 0.4172 | 0.7407 | 0.4385 |
| History + theme features | 0.4163 | 0.7409 | 0.4385 |

Adding themes changes PR AUC by −0.0001 (paired bootstrap 95% interval −0.005 to +0.005) and ROC AUC by +0.001 (−0.001 to +0.003). **The theme features do not measurably improve the model.** A likely reason: the history features already count an establishment's past violations (all, critical and major) and their timing. Knowing which theme those violations belonged to adds little beyond that for predicting the next critical violation. The themes remain useful to describe *what* went wrong, for the summaries and the app.

```bash
# From the repo root, in the ML environment (ml requirements + google-cloud-bigquery/storage):
python genai/src/theme_model_comparison.py --metadata gs://ba882-team10-inspections-landing/ml/artifacts --mlflow
```

## Operations and verification

The ingestion and DevOps owners coordinate scheduled execution after successful mart refreshes. The tag job processes bounded batches of new descriptions; feature generation follows completed tagging and warehouse tests. Record the actual source and output dataset, selected model, prompt version and hash, source counts, tag coverage and evaluation results. Validate output uniqueness before integration:

```sql
SELECT description_key, provider, model, prompt_version, prompt_sha256, COUNT(*) AS n
FROM `<project>.<genai_dataset>.violation_theme_tags`
GROUP BY 1, 2, 3, 4, 5
HAVING COUNT(*) > 1;
```

The query should return no rows. Verify the corresponding feature key uniqueness and that the downstream join does not multiply inspection rows. Validate schema and permissions, execute a bounded live run, inspect output quality and obtain teammate review before closing issues. Local regression tests use synthetic records and do not establish live BigQuery execution, Gemini quality or deployed scheduling.

## Restaurant summaries (#28)

`prepare_summary_history.py` constructs the traceable inspection evidence bundle from the independent inspection ledger and linked violation details, preserving zero-detail visits, original IDs, source comments, statuses and completeness. `generate_summaries.py` generates factual claims from that bundle and validates exact quotes, source relationships, result-code wording, dates and summary limits. Its instructions are read from `prompts/restaurant_summary_claims_v3.txt`. This workflow retrieves history directly from BigQuery by license number and uses the retrieved context for generation. It does not require an embedding index or an autonomous query agent.

```bash
# Generate and export pending claims for review in a bounded batch.
python genai/src/summary_job.py --limit 10 --review-file genai/outputs/summary_review.csv
# Enter approved/rejected, reviewer, and any review_note after checking evidence.
python genai/src/summary_job.py --publish-reviews genai/outputs/summary_review.csv
# Continue with --after-license and a new review filename.

# A fixed list instead (one license number per line, # comments allowed), e.g. the demo restaurants.
# --keep-going stores a rejected restaurant as generation_failed and moves on; the run still exits non-zero.
python genai/src/summary_job.py --licenses-file genai/outputs/summary-review/demo_licenses.txt \
  --review-file genai/outputs/summary-review/review.csv --keep-going
```

First live run (2026-12-07): the 20 restaurants ranked highest by `dev_bruce_ml.ml_risk_scores` (score date 2026-10-20, model `risk-v1-20261206`), history before 2026-12-07. The validator accepted 17 of 20 on the first attempt and 18 after one retry of the 3 rejected restaurants; those 18 are `pending` human review. Two stayed `generation_failed`. All rejections but one broke the same rule: a claim named an inspection result code (for example `HE_FailExt`) but cited only an inspector comment, not the `result_code` field. The other cited a violation with an empty `violation_id`. The prompt was not changed, because that would create a new prompt version.

Human review (Yanlun, 2026-12-07) approved 16 of the 18 and rejected 2:
- One summary called a failed inspection only "recorded".
- One summary said the inspector called a temperature unsafe; the comment only gives the reading.

The reviewer did not count it as an error that most approved summaries pick some inspection results and leave out others, often the passing re-inspection that followed a failure. The app should therefore show the restaurant's latest inspection result next to the summary.

Use `--license-number` for a specific establishment. The default evidence window is the latest five inspections before the exclusive UTC date cutoff; set `--as-of` for a reproducible historical run and `--recent-inspections` for a different history size. The complete retrieved ledger preserves the original selection counts. The evidence `source_hash` records the original full bundle including cutoff. A separate content hash excludes the moving cutoff so unchanged evidence does not require another model call or human approval. Changed evidence generates a new pending summary; a failed generation invalidates the old approval for that establishment and stops the run for investigation (with `--keep-going`, at the end of the run). A restaurant without eligible inspection history receives `no_evidence` and no summary. No summary should be interpreted as a present-day safety guarantee or a predicted risk score.

`restaurant_summaries` is keyed by `(license_number, provider, model, prompt_version, prompt_sha256)` and stores `source_hash`, `content_hash`, `as_of`, `summary`, `claims_json`, `evidence_json`, `review_status`, `reviewer`, `review_note`, and `generated_at` (UTC ISO string). Structural validation cannot establish that a claim is semantically entailed by its cited source. Reviewers should spot-check the actual findings, dates, exact result codes, distinctions between violation status and inspection outcome, and whether any asserted corrective action is supported. Only mark a summary approved after verifying its meaning. Reviews refer to the exact `source_hash`; stale review files cannot approve changed evidence. The app should display verified historical findings from approved current records for one agreed provider/model/prompt version; display an appropriate status for pending, rejected, no-evidence or generation-failed records. Do not expose internal review notes unnecessarily.

For scheduled refresh, `genai_weekly_refresh` calls `summary_job.refresh_existing` (CLI: `python genai/src/summary_job.py --existing`). It re-checks only restaurants that already have a summary, so the population is decided by whoever generates the first summaries; it never summarizes all establishments. Coordinate the population, cost budget, non-overlapping execution, retry policy and successful-run freshness indicator with the scheduler and app owners. A generation failure interrupts the batch; remaining records have not been refreshed. Resume using the last completed license and check freshness before displaying earlier outputs. The job is an executable entry point; the team's DAG and application remain in their existing workstreams. Actual scheduling, spot checks and live integration must be verified before closing Issue #28.
