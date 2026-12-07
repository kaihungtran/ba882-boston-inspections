# Error analysis: tagging_v2 vs. human labels (final, 2026-12-07)

**Run:** `tagging_v2` with `gemini/gemini-3.1-flash-lite`. Gold labels are `labels/labels_yanlun.csv`: one annotator, a single pass, frozen before any model answers were seen. Scored with `tag_evaluation.py evaluate --split all`; full output is in `evaluation-all.json` and `errors-all.csv`.

**Coverage:** all 454 descriptions are tagged and all 200 sampled descriptions have a prediction. The run hit the free-tier daily quota (500 requests per model) on 12/6 and was finished on 12/7 on the paid tier with the same key, model, prompt and prompt hash, so it is one tag version. `evaluation_log.jsonl` records three scoring runs: a preliminary one on 12/6 with 185 of 200 predictions, and two identical final runs on 12/7 from two working sessions (79.5% both times).

## Headline numbers

| Measure | Value |
|---|---|
| Coverage of the sample | 200 / 200 (100%) |
| Accuracy, sampled descriptions | 79.5% |
| Model-only accuracy (13 override items excluded) | 78.1% on 187 descriptions |
| Estimated accuracy, all 454 descriptions | 81.5% |
| Estimated accuracy, all violation rows | 79.8% |
| Macro F1 | 81.3% |
| Head stratum (top 100 descriptions) / tail stratum | 76.0% / 83.0% |
| Confident / unsure labels | 80.1% / 71.4% (14 unsure items) |

| Theme | Support | Precision | Recall |
|---|---|---|---|
| temperature_control | 20 | 89.5% | 85.0% |
| pest_control | 5 | 100.0% | 100.0% |
| personal_hygiene | 23 | 86.7% | 56.5% |
| cleanliness | 37 | 78.6% | 59.5% |
| facilities | 58 | 78.1% | 86.2% |
| other | 57 | 75.4% | 91.2% |

## The 41 errors, by cause

Each error was compared with the written guide (`tag_labeling_guide.md`). The guide's own categories are used: guide unclear, title too short, or model mistake. A fourth category had to be added. The classification below is an analyst's reading made after the model answers were seen. **It does not change any gold label.** Labels stay frozen, as the protocol requires.

### A. The gold label departs from an explicit rule in the guide, and the model followed that rule (29)

| Guide rule | Items (gold → model) |
|---|---|
| Person in charge, management, certification and knowledge → `other` | D089 PIC Performing Duties, D054 PIC Knowledge, D192 Person-In-Charge-Duties, D085 Certified Food Protection Manager, D059 and D067 Demonstration, D112 Assignment (all `personal_hygiene` → `other`) |
| Storage of clean utensils and single-service articles → `other` (decision 2) | D088 Food Utensil Storage, D017 Single Service Articles Stored Dispensed (`cleanliness` → `other`) |
| Protecting food from contamination and cross-contamination → `other` | D002 Separation Segregation Cross Contamination (`facilities`), D078 Kitchenware and Tableware-Preventing Contamination (`cleanliness`), D071 Consumer Self-Service Operations (`personal_hygiene`) |
| Medicines; toxic chemicals → `other` | D003 Medicines FirstAid Storage, D018 Chemicals for Washing… Fruits and Vegetables (`facilities` → `other`) |
| Consumer advisories → `other` | D086 Consumption of Animal Foods that are Raw Undercooked… (`temperature_control` → `other`) |
| Date marking → `temperature_control` (decision 1) | D134 Ready-To-Eat TCS Food Date Marking (`other` → `temperature_control`) |
| Test kits and sanitizer testing → `cleanliness` | D103 Test Kit Provided, D177 Sanitizing Solutions Testing Devices (`personal_hygiene` → `cleanliness`) |
| Dishwashing temperatures → `cleanliness` | D076 Temperature Measuring Devices… Warewashing (`temperature_control` → `cleanliness`) |
| Hand-washing signs; using a hand sink only for hand washing → `personal_hygiene` | D041 Handwashing Signage, D101 Using a Handwashing Sink-Operation and Maintenance (`facilities` → `personal_hygiene`) |
| A title that says "Clean" → `cleanliness` (rule 4 comes before rule 5) | D141 Non-Food Contact Surfaces Clean (43,520 rows; `other`), D117 Toilet Enclosed Clean (`facilities`) |
| Materials, construction, installation, plumbing and walls/ceilings → `facilities` | D160 Surface Characteristics-Indoor Areas, D082 Walls and Ceilings Attachments, D111 Service Sink, D069 Outdoor Storage Surface, D125 Other Liquid Wastes and Rainwater (`cleanliness` → `facilities`); D196 Fixed Equipment Elevation or Sealing (`other` → `facilities`) |

The largest single pattern is **person in charge labeled as `personal_hygiene`** (7 items). It alone explains most of the low `personal_hygiene` recall. The guide's rule 6 assigns these titles to `other`.

### B. The guide does not settle it, or the title is too short or mixes themes (11)

- D098 (A) Equipment Food-Contact Surfaces Nonfood-Contact Surfaces… (truncated title; gold `cleanliness`, model `facilities`)
- D046 Warewashing Machine Data Plate Operation Specifications, D129 Warewashing Machines Internal Baffles (equipment design vs. dishwashing operation; gold `cleanliness`, model `facilities`)
- D102 Outside Receptacles (refuse containers vs. debris; gold `cleanliness`, model `facilities`)
- D026 Dispensing Equipment Protection of Equipment and Food (gold `facilities`, model `other`)
- D154 Toilet Tissue Availability (gold `other`, model `facilities`)
- D118 Soiled and Clean Tableware (gold `other`, model `cleanliness`)
- D146 Inadequate Facilities/Cooling Methods (gold `facilities`, model `temperature_control`)
- D164 Cooling Heating and Holding Capacities-Equipment (gold `temperature_control`, model `facilities`)
- D030 Removing Mobile Food Establishment Wastes (refuse handling vs. debris; gold `cleanliness`, model `facilities`)
- D031 System Flushing and Disinfection (plumbing system vs. sanitizing; gold `cleanliness`, model `facilities`)

### C. Clear model mistake (1)

- D079 Clean-up of Vomiting and Diarrheal Events (gold `cleanliness`, model `other`). Rule 4 covers cleaning procedures.

## What this means

- The measured accuracy is agreement with **one annotator's single pass**. In 29 of the 41 disagreements, the human label departs from a rule the guide states explicitly. This is the main limitation of skipping a second annotator or a re-check. The reported numbers are therefore conservative estimates of agreement with the guide itself, but they are the numbers we report.
- No label is changed after seeing the model answers. A clean way to measure annotator error would be a blind second pass of the 29 category-A items by someone who has not seen the model output. That is optional, and not planned because of time.
- Genuine model weaknesses (B and C) concentrate in equipment titles that sit between design and dishwashing, refuse containers, and truncated titles. A future `tagging_v3` could add rules for these. All 200 sampled items, including `holdout`, have now been scored and their errors read. A v3 score on this sample would therefore not be independent: it would need freshly labeled descriptions.
