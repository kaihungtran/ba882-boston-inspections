# Violation theme labeling guide (Issue #27)

**Status: decisions recorded 2026-12-02.** This guide defines the six themes. The same rules are written into [prompts/tagging_v2.txt](prompts/tagging_v2.txt), and the fixed overrides into [prompts/tagging_v2_overrides.csv](prompts/tagging_v2_overrides.csv), so the model and the annotator work from the same definitions. Any change must be made in all three files together, before v2 tags are generated. `tests/test_prompts.py` checks that they stay consistent.

## What you label

- **One row = one distinct violation description.** This is the same unit the model classifies. There are 454 distinct descriptions in total. The sample has 200: the 100 most frequent descriptions, which cover 89% of all violation rows, plus 100 drawn at random from the remaining 354.
- **Judge from the description text only.** The model sees only this text. Do not look up inspector comments, the model's answers (including old v1 tags in the local explorer), or `sample.csv`. You may use this guide, including its override table, and general food-safety knowledge.
- **Choose exactly one primary theme.** If a title mixes two themes, apply the decision order below.
- **Unsure:** if the text is too short or vague to decide, still give your best guess and tick `unsure`. Use `note` for anything worth recording. Unsure items are reported separately, so ticking the box costs nothing.

## Decision order

Take the first rule that applies. Titles in the override table at the end skip these rules.

1. **Pests or animals are named** (insects, rodents, vermin, birds, animals, pesticides, bait, insect control devices): `pest_control`. A structure that keeps pests out but names no pest (outer openings, barriers, covers) is `facilities`.
2. **Food time or temperature** (cooking, cooling, reheating, thawing, hot or cold holding, date marking, time as a public health control, food thermometers): `temperature_control`. Temperatures of dishwashing water or machines are *not* food temperatures. They go to `cleanliness`.
3. **Employee hygiene or health** (when and how to wash hands, hand-washing supplies and signs, gloves and bare-hand contact, hair restraints, clean clothing, eating or smoking at work, jewelry, fingernails, illness, exclusion and restriction of staff): `personal_hygiene`. This also covers keeping a hand sink accessible and using it only for hand washing. The hand-washing *sink itself* (installation, number, location, plumbing) is `facilities`.
4. **Cleaning or sanitizing**: the condition (clean or dirty), the procedure or frequency, sanitizer type and concentration, test kits, dishwashing (warewashing) operation and its water temperatures, wiping cloths and sponges, and litter, clutter, debris or unnecessary items on the premises: `cleanliness`. **"Cleanability"** is a design property, so it goes to `facilities`.
5. **The physical facility or equipment**: design, materials, construction, installation, capacity, repair and maintenance of floors, walls, ceilings, equipment, plumbing, sewage, backflow, ventilation, lighting, toilets, dressing rooms and lockers, and refuse areas or containers: `facilities`.
6. **Anything else that is clear**: management and person in charge, certification and knowledge, approved source, food labels and records, consumer advisories, protecting food from contamination and cross-contamination, food storage and display, storage of clean utensils, linens and single-service articles, toxic chemicals, medicines and employees' personal care items, permits, variances and HACCP: `other`.

## Themes and examples

The examples below were deliberately taken from descriptions that are **not** in the 200-item sample.

| Theme | Includes | Examples | Not this theme |
|---|---|---|---|
| `temperature_control` | Food cooking, cooling, reheating, thawing, holding, date marking; food thermometers | Reheating · Non-Continuous Cooking of Raw Animal Foods (Pf) · Temperature Measuring Devices Food-Accuracy (Pf) · Food Temperature Measuring Devices (Pf) · Time/Temperature Control for Safety Food Slacking (C) | Mechanical Warewashing Equipment Wash Solution Temperature (Pf) → `cleanliness` |
| `pest_control` | Pests and animals, pest control measures and chemicals | Rodent Bait Stations (P) · Pesticide Usage · Prohibiting Animals (Pf) · Insect Control Devices Design and Installation (C) · Restricted Use Pesticides Criteria (P) | Exterior Walls and Roofs Protective Barrier (C), which names no pest, → `facilities` |
| `personal_hygiene` | Employee hand hygiene, personal cleanliness, health and exclusion | When to Wash (P) · Clean condition-Hands and Arms (P) · (A) Gloves Use Limitation (P) · Eating Drinking or Using Tobacco (C) · Prohibition-Jewelry (C) · Personnel w/ Infections Restricted/Excluded | Handwashing Sinks Installation (Pf), Handwashing Sinks-Location and Placement (Pf) → `facilities` |
| `cleanliness` | Clean or dirty condition, cleaning and sanitizing, dishwashing, litter and clutter | Improper Cleaning of Receptacles · Cleaning Procedure (P) · Rinsing Procedures (C) · Warewashing Equipment Determining Chemical Sanitizer Concentration (Pf) · Low Sanitizer Alarm · Wet Cleaning (C) | Food-Contact Surfaces-Cleanability (Pf) → `facilities` |
| `facilities` | Design, construction, installation, repair of the premises and equipment; plumbing, ventilation, lighting, refuse areas, dressing rooms | Maintaining Refuse Areas and Enclosures (C) · Characteristics-Materials for Construction and Repair (C) · Mop Sink not Provided · Sewage and Waste Water · Light Bulbs Protective Shielding (C) · Designation-Dressing Areas and Lockers (C) | Improper Cleaning of Receptacles → `cleanliness` |
| `other` | Management, source, labeling, records, contamination prevention, storage, chemicals, permits | Approved Source · Person in charge Assigned · Toxic Items: Original Container · Standards of Identity (C) · Food Storage Prohibited Areas (C) · Proper storage of clean linen · Storage-Other Personal Care Items (C) | Use `other` for *clear* topics outside the five themes. A vague title gets your best guess plus `unsure`, not an automatic `other`. |

## Decisions (2026-12-02)

| # | Question | Decision | Reason |
|---|---|---|---|
| 1 | Date marking; time as a public health control | `temperature_control` | The FDA inspection form groups them with cooking and holding under "time/temperature control for safety". |
| 2 | Storage of clean utensils, linens, single-service articles | `other` | They are about protection from contamination; comments describe where and how items are stored, not dirt. |
| 3 | Titles whose meaning the text cannot convey (bare object names, truncated headings) | **Override table** below | The same words can mean opposite things. "Non-Food Contact Surfaces" is cited under a design section (4-202.16), while "Nonfood Contact Surfaces (C)" is cited under a cleaning section (4-602.13). |
| 4 | Structures that keep pests out but name no pest | `facilities` | Follows the wording and the FDA grouping (physical facilities). |
| 5 | Dressing rooms, lockers; employees' personal items | Dressing rooms and lockers → `facilities`; personal care items → `other` | Follows the FDA grouping: physical facilities; toxic materials, medicines and personal care items. |
| 6 | A seventh theme (`food_protection`)? | No: keep six themes | Existing v1 tags put 21.8% of rows in `other`. Adding a theme would change the prompt, `contracts.py` and the 24 ML feature columns before 12/8. |
| — | "Maintenance" titles cited mostly for dirt or clutter | Override to `cleanliness` (floors, outside refuse storage, premises); walls/ceilings stay `facilities` | Evidence from comments. Sampled walls/ceilings comments split about evenly between repair and cleaning, so the title decides. |

## Override table

These titles get a fixed theme. It was decided from the violation code and the inspector comments, because the title alone does not carry the meaning. The tagger assigns these themes without calling the model, and the evaluation reports model-only accuracy with these items excluded. **Annotator: label these titles with the theme shown.** The screen covered the 100 most frequent descriptions, plus titles raised in the decisions above.

| Title | Theme | Code | Evidence |
|---|---|---|---|
| Non-Food Contact Surfaces | `facilities` | 15-4-202.16 | Design section; 65% of comments mention repair or damage |
| Nonfood Contact Surfaces (C) | `cleanliness` | 590.004/4-602.13-C | Cleaning-frequency section; 99% of comments describe cleaning |
| Nonfood-Contact Surfaces (C) | `facilities` | 4-202.16 / 4-101.19 | Design and material sections |
| Cutting Surfaces (C) | `facilities` | 4-501.12 | Resurfacing scored cutting surfaces; 75% of comments mention repair |
| Three Compartment Sink | `facilities` | 4-301.12 | Sink compartment requirement (equipment provision) |
| Number Convenient | `facilities` | 5-203.11 | Hand-washing sink numbers and capacities |
| Location Accessible | `personal_hygiene` | 5-204/205.11 | Hand sink blocked or used as a dump sink |
| Adequate Number Frequency Vermin Proof | `facilities` | 5-501.13–.17 | Refuse receptacles: number, covers, pickup frequency |
| Clean Cloths Hair Restraint | `personal_hygiene` | 2-304/402.11 | Clean outer clothing and hair restraints; comments are almost all about hair restraints |
| Separation/Sanitizer Criteria | `other` | 7-201/204.11 | Toxic materials; comments describe chemicals stored next to food |
| Receptacles (C) | `facilities` | 5-501.13 | Refuse receptacle construction and covers |
| Improper Maintenance of Floors | `cleanliness` | 6-501.11–.12 | 80% of comments describe dirty floors |
| Outside Storage Improperly Maintained | `cleanliness` | 5-501.111/.115 | 83% of comments describe debris or cleaning around dumpsters |
| Premises Maintained | `cleanliness` | 6-501.113/.114 | Comments mostly require removing unnecessary items and clutter |

## Procedure

One annotator (Yanlun) labels all 200 descriptions in a single pass. There is no second annotator, no adjudication and no re-check pass (decided 2026-12-02, because of time before the 12/8 demo).

1. **Freeze the rules.** Any change to this guide, the prompt or the override file must be made in all three together, before v2 tags are generated.
2. **Practice set (optional).** `calibration.csv` holds 20 descriptions that are *not* in the sample. Labeling them is a warm-up for the rules; the answers are not scored or kept.
3. **Set up the sheet.** Import `labels_template.csv` into a Google Sheet (File → Import → Upload → Replace current sheet).
   - On the `theme` column, add Data → Data validation → Dropdown with the six keys: `temperature_control`, `pest_control`, `personal_hygiene`, `cleanliness`, `facilities`, `other`.
   - Format the `unsure` column as Insert → Checkbox.
   - Do not sort, delete or edit `item_id` or `violation_description`. The scorer checks both columns.
4. **Label once.** Label all 200 rows from the title and this guide only. Short titles take about 10 seconds each, so plan on about 40 minutes. Download the sheet as CSV and save it as `outputs/tag-eval/labels/labels_yanlun.csv`. Labels are final once submitted and are never changed after model answers have been seen.
5. **Score the model.** v2 was frozen before any model answers on the sample were seen, so `evaluate --split all` gives the reported result. If a prompt revision is planned instead, score `dev` first and look only at its errors. `holdout` then gives the number for the revised version.

## What gets reported

- Accuracy on the sampled descriptions, with and without the override items (pipeline versus model only), plus stratified estimates for all 454 descriptions and for all violation rows.
- Per-theme precision and recall, the confusion matrix, and accuracy on unsure versus confident items.
- An error list with the model's stated reason and the annotator's notes, for error analysis. For each error, decide whether the guide was unclear, the title was too short, or the model made a mistake.
- **Limitation:** the gold labels come from one annotator, so there is no inter-annotator agreement figure, and accuracy means agreement with one person's reading of this guide. The tool still supports a second annotator (`agreement`, Cohen's kappa, blind adjudication) if one is added later.
