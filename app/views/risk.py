import html

import charts
import pandas as pd
import streamlit as st
import ui

import data

CATEGORY_NAMES = {"FS": "Full-service restaurant", "FT": "Restaurant with take-out", "RF": "Retail food store",
                  "MFW": "Mobile vendor"}
STALE_AFTER_DAYS = 14  # same threshold as ml/src/score.py

ui.page_header(
    "Risk model · Phase 2",
    "Restaurant risk scores",
    "The chance that an establishment's <b>next routine inspection finds a critical violation</b>, from the "
    "team's ML model (XGBoost, scored weekly into ml_risk_scores). Use it to decide which places to "
    "inspect first. A Low score is not a clean bill of health, and every establishment stays on its "
    "required inspection cycle.",
)

scores = data.risk_scores()
if scores.empty:
    st.info("No risk scores yet. Run `python -m ml.src.score` (see ml/src/README.md).")
    st.stop()

scores["category"] = scores["license_category"].map(CATEGORY_NAMES).fillna(scores["license_category"])
score_date = pd.Timestamp(scores["score_date"].iloc[0]).date()
data_through = pd.Timestamp(scores["data_through"].iloc[0]).date()

tiers = scores.groupby("risk_tier")["risk_score"].agg(["size", "mean"])
ui.stat_row([
    ("High risk", f"{int(tiers.loc['High', 'size']):,}", f"average chance {tiers.loc['High', 'mean']:.0%}"),
    ("Medium risk", f"{int(tiers.loc['Medium', 'size']):,}", f"average chance {tiers.loc['Medium', 'mean']:.0%}"),
    ("Low risk", f"{int(tiers.loc['Low', 'size']):,}", f"average chance {tiers.loc['Low', 'mean']:.0%}"),
    ("Scored as of", score_date.strftime("%d %b %Y"), f"inspections through {data_through:%d %b %Y}"),
])
lag = (score_date - data_through).days
if lag > STALE_AFTER_DAYS:
    st.warning(f"These scores use data that is {lag} days old (last inspection on file: {data_through:%d %b %Y}).")

# ---------- Filters ----------
c1, c2, c3, c4 = st.columns([1.6, 1.2, 1.4, 1.4])
search = c1.text_input("Search by name or address", placeholder="e.g. Chinatown, Shaw's")
selected_tiers = c2.multiselect("Risk tier", charts.RISK_TIERS[::-1], default=["High", "Medium"])
hoods = sorted(scores["neighborhood"].dropna().unique())
selected_hoods = c3.multiselect("Neighborhood", hoods, placeholder="All neighborhoods")
cats = [c for c in CATEGORY_NAMES.values() if c in set(scores["category"])]
selected_cats = c4.multiselect("Type", cats, placeholder="All types")

mask = scores["risk_tier"].isin(selected_tiers)
if selected_hoods:
    mask &= scores["neighborhood"].isin(selected_hoods)
if selected_cats:
    mask &= scores["category"].isin(selected_cats)
if search.strip():
    needle = search.strip().lower()
    mask &= (scores["business_name"].fillna("").str.lower().str.contains(needle, regex=False)
             | scores["address"].fillna("").str.lower().str.contains(needle, regex=False)
             | scores["neighborhood"].fillna("").str.lower().str.contains(needle, regex=False))
shown = scores[mask]
if shown.empty:
    st.info("No establishments match these filters.")
    st.stop()

# ---------- Map and list ----------
ui.section("Where they are", f"{len(shown):,} establishments · darker and larger is riskier · hover for details")
charts.risk_map(shown)

ui.section("Ranked list", "riskiest first · reasons describe the inspection record, not a finding")
st.dataframe(
    shown[["risk_rank", "business_name", "address", "neighborhood", "category", "risk_score", "risk_tier",
           "top_reasons"]],
    hide_index=True,
    width="stretch",
    height=420,
    column_config={
        "risk_rank": st.column_config.NumberColumn("Rank", format="%d", help="1 = riskiest active establishment"),
        "business_name": "Establishment",
        "address": "Address",
        "neighborhood": "Neighborhood",
        "category": "Type",
        "risk_score": st.column_config.ProgressColumn(
            "Chance of a critical", format="percent", min_value=0, max_value=1,
            help="Calibrated probability that the next routine inspection finds a critical (***) violation"),
        "risk_tier": "Tier",
        "top_reasons": st.column_config.TextColumn("Why", width="large"),
    },
)
st.download_button("Download this list (CSV)", shown.drop(columns=["category"]).to_csv(index=False),
                   file_name=f"risk_scores_{score_date}.csv", mime="text/csv")

# ---------- One establishment ----------
ui.section("Look up an establishment", "any active license, whatever the filters above")
labels = scores["business_name"].fillna("(no name)") + " · " + scores["address"].fillna("")
pick = st.selectbox("Establishment", scores.index, format_func=lambda i: labels[i], index=None,
                    placeholder="Type a name…")
if pick is not None:
    row = scores.loc[pick]
    ui.stat_row([
        ("Chance of a critical", f"{row['risk_score']:.0%}", f"{row['risk_tier']} risk"),
        ("Rank", f"{int(row['risk_rank']):,} of {len(scores):,}", f"top {100 - row['risk_percentile']:.0f}%"),
        ("Type", str(row["category"]), str(row["neighborhood"] or "neighborhood unknown")),
    ])
    reasons = [r for r in str(row["top_reasons"] or "").split("; ") if r]
    st.markdown("**Why:**\n" + "\n".join(f"- {html.escape(r)}" for r in reasons))
    st.caption("An inspection summary written from this establishment's records (GenAI) will appear here "
               "once that pipeline publishes its output.")

st.caption(f"Model {scores['model_version'].iloc[0]}. Tiers: High = top 10% of risk, Medium = next 20%. "
           "How the model was built and tested: ml/MODEL_CARD.md.")
