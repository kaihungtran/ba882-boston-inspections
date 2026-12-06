# Model card: critical-violation risk model (`risk-v1-20261206`)

**Owner:** Machine learning (Bruce) · **Trained:** 2026-12-06 · **Code:** [`src/train.py`](src/train.py) · **Scores:** `dev_bruce_ml.ml_risk_scores`

## What it does
It ranks every active Boston food establishment by the chance that its **next routine inspection records at least one critical (`***`) violation**. Inspectors can then visit the riskiest places first. The model outputs a probability, a rank, a High / Medium / Low tier, and up to three plain-English reasons per establishment.

It is a **prioritization aid, not a verdict**. A Low score doesn't mean a place is safe, and a High score doesn't mean a violation will be found.

## Data
- **Source:** the dbt warehouse built from data.boston.gov, specifically `dev_granthan_marts` / `dev_granthan_intermediate`. These are developer builds from branch `dbt/13-marts`. Features are rebuilt in `dev_bruce_ml.ml_features` by [`sql/ml_feature_base.sql`](sql/ml_feature_base.sql).
- **Rows:** 120,762 routine inspections from 2006-04-04 to 2026-10-19 (follow-up visits are excluded as targets but kept as history).
- **Target:** `target = 1` if the inspection recorded any `***` violation.
  - Base rate: 30.1% in train, 20.0% in valid, 23.8% in test.
  - The rate dropped when Boston adopted the FDA Food Code in 2019. The `fda_code_era` flag lets the model learn the shift.
- **Split by time, never at random:**

| Split | Dates | Rows | Base rate | Used for |
|---|---|---|---|---|
| Train | 2006-04-04 → 2024-10-19 | 105,986 | 30.1% | Fitting |
| Valid | 2024-10-21 → 2025-10-18 | 7,150 | 20.0% | All choices: hyperparameters, model family, calibration, experiments |
| Test | 2025-10-20 → 2026-10-19 | 7,626 | 23.8% | Scored once at the end |

## Features (30)
Every feature uses only information from **before** the inspection date (windows end at `1 PRECEDING`). They match the dbt history table exactly: 0 mismatches over 195,652 inspections.

- **The establishment's own history (21).** Examples: critical violations at the last routine visit and the one before; the share of past visits with a critical; violations and critical violations in the past year and in total; days since the first, previous and last routine visit; number of prior inspections; failed previous visit; prior enforcement actions (hearings, closures); `month`; `fda_code_era`.
- **Area signals within 250 m (7).**
  - Rodent/pest and other food-safety 311 calls in the past 90 and 365 days.
  - Neighboring establishments' inspection count, critical rate and pest findings in the past year.
  - A flag for whether the location is known.
  - 311 counts exist from April 2019 onward and are NULL before that.
- **Categorical (2):** license category (FS / FT / RF / MFW) and neighborhood.
- **Never used:** current license status, issue or expiry dates (they only reflect today's snapshot), or anything about the inspection being predicted.

## Model
- **XGBoost:** 143 trees, depth 5, learning rate 0.05, `min_child_weight` 20, `reg_lambda` 10, 80% row and column subsampling. Missing values are handled natively and categoricals are one-hot encoded.
- **Selection:** best validation PR AUC out of 3 logistic-regression, 12 sklearn gradient-boosting and 12 XGBoost configurations. XGBoost beat the next family by more than the 0.002 tie margin.
- **Calibration:** sigmoid (Platt). Isotonic scored a similar Brier but ties many scores, which blurs a ranked list.
  - Within the validation year, calibration did not improve Brier: uncalibrated 0.1419, sigmoid 0.1440.
  - Its job is to anchor probabilities to a recent year's base rate, which moves (20% in valid, 24% in test).
- **Production artifact:**
  - The same configuration is refit on all rows before 2025-10-20, then calibrated on the test year (the most recent labelled data).
  - **The test metrics below come from the earlier model** (fit on train, calibrated on valid), so they are honest out-of-time numbers.
  - Saved in `ml/artifacts/risk-v1-20261206/` (gitignored). Load it with `model_io.load_bundle()`.

## Results
Test year, scored once. Each figure is the value for the test year (Oct 2025–Oct 2026), with the validation year in brackets.

| Model | ROC AUC | PR AUC | Precision, top 10% | Precision, top 20% | Lift, top 20% | Recall, top 20% |
|---|---|---|---|---|---|---|
| Rule: critical violations at last routine visit | 0.613 (0.635) | 0.312 (0.303) | 44.2% | 41.1% | 1.73 | 34.5% |
| Rule: critical violations in the past year | 0.602 (0.647) | 0.307 (0.310) | 42.9% | 38.0% | 1.59 | 31.8% |
| Logistic regression | 0.696 (0.724) | 0.405 (0.400) | 47.6% | 42.6% | 1.79 | 35.7% |
| Gradient boosting (sklearn) | 0.710 (0.745) | 0.425 (0.426) | 50.7% | 45.3% | 1.90 | 38.0% |
| **XGBoost, calibrated (final)** | **0.721** (0.750) | **0.431** (0.431) | **52.4%** | **46.8%** | **1.96** | **39.2%** |

- **Top of the list:**
  - Of the 100 highest-scored test inspections, 59% found a critical violation, against a 23.8% base rate. Of the top 200, 57% did.
  - Visiting the riskiest 20% finds **39% of all critical violations**. The best rule finds 32%; a random order finds 20%.
- **Against the Phase 1 baseline** (notebook 01: gradient boosting, test ROC AUC 0.72, top-20% precision 45%), ROC AUC is the same and top-20% precision is 2 points higher. Most of the signal was already in the history features.
- **Calibration on test:** predictions rank well, with observed rates rising steadily by decile. But the test year ran about 4 points above the valid-calibrated predictions (mean predicted 20.0%, observed 23.8%). That gap is the reason production is recalibrated on the test year.
- **Caveat:** the number of trees was picked by early stopping on valid, so the valid numbers are slightly optimistic. The test numbers are not affected.

## Experiments
All on valid, with XGBoost.

| Question | Setting | Valid PR AUC |
|---|---|---|
| **Training window** | All years (2006+) with era flag | **0.431** |
| | Since 2015 | 0.424 |
| | Since 2020 | 0.424 |
| **Feature groups** | History only | 0.418 |
| | + license category and neighborhood | 0.421 |
| | + area signals (311 calls, nearby inspections) | 0.428 |
| | All features | **0.431** |
| **Alternative target** | Any `**` or `***` violation | 0.709 (base rate ~47%, so not comparable) |

- **Older history helps.** Dropping pre-2015 or pre-2020 rows loses about 0.007 PR AUC.
- **Area signals add the most** after own history, about +0.010 PR AUC. Category and neighborhood add +0.003.
- The `**`-or-`***` target is easier to predict, but it is a different question. The official target stays `***`.

## What drives the predictions
Permutation importance on valid, measured as the drop in PR AUC when the feature is shuffled. The top 10:

1. Neighbors' critical rate within 250 m in the past year (0.018)
2. Days since first inspection (0.017)
3. Violations at all prior visits (0.015)
4. Critical violations at the last routine visit (0.014)
5. Share of past visits with a critical (0.011)
6. Violations at the previous visit (0.009)
7. Days since the previous visit (0.007)
8. Days since the last routine visit (0.005)
9. Any critical at the last routine visit (0.005)
10. Violations in the past year (0.004)

Figures are in `reports/figures/phase2_fig1_gains.png` … `phase2_fig5_experiments.png`.

## Tiers
- **Cutoffs:** taken from the production model's predictions on the test year.
  - **High:** at least 0.449 (top 10%).
  - **Medium:** at least 0.255 (next 20%).
  - **Low:** below 0.255.
- **First scoring run** (score date 2026-10-20, 4,098 active licenses): 322 High, 850 Medium, 2,926 Low.
- **By license category:** High is mostly full-service (FS: 192) and take-out (FT: 121) restaurants. Retail has 9, and mobile vendors none.

## Limitations
- **Stale data.** The warehouse ends at 2026-10-19, and production `marts` hasn't been built yet. The first scores are dated 2026-10-20, the day after the last data. If features are scored at today's date without fresh data, the time-since features run long and the 311 windows come out partly empty, which biases scores low. `score.py` warns when the data is more than 14 days old.
- **Base rate drifts year to year** (20% → 24%), so recalibrate when retraining.
- **Neighborhood and area features** need a location. About 8% of recent inspections have none, and their area features are NULL.
- **Fairness.** Area features (neighbors' critical rate, 311 calls) can raise the score of a clean establishment in a high-violation area, and 311 reporting rates differ by neighborhood. Use the reasons column, and don't treat a score as evidence about a specific business.
- **Not yet included:** the GenAI violation-theme features (`prior_critical_by_theme_*`), which are waiting for live tagging runs.
- **Active population:** this is the `is_active_license` snapshot from the inspections feed. Places licensed since the last data load are missing.

## Retrain and score
```bash
python -m ml.src.features --score-date <YYYY-MM-DD>   # rebuild feature tables in BQ (also refreshes data/ml_features.parquet when reloaded)
python -m ml.src.train --refresh-data                 # tune, evaluate, save new LATEST bundle, figures, metrics -> BQ
python -m ml.src.score --score-date <YYYY-MM-DD>      # write ml_risk_scores
```
Move the split dates forward with the `ML_VALID_START` and `ML_TEST_START` environment variables. Run metrics are in `ml/artifacts/<version>/metrics.json` and in `dev_bruce_ml.ml_model_metrics`.
