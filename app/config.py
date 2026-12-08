"""Settings, read from the repo-root .env locally or from Streamlit secrets when deployed
(Community Cloud has no .env). Never hardcode project or dataset names."""

import os
import re
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

# BigQuery identifiers are interpolated into SQL, so only allow safe characters.
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9\-]{4,61}[a-z0-9]$")
_DATASET_RE = re.compile(r"^[A-Za-z0-9_]{1,1024}$")


# Days since the last load before data counts as behind / stale. Same thresholds as the
# source freshness check in dbt/models/staging/_sources.yml (warn_after / error_after).
FRESH_WARN_DAYS = 2
FRESH_ERROR_DAYS = 4


class ConfigError(RuntimeError):
    pass


def _setting(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        try:
            value = st.secrets.get(name)  # deployed: Settings → Secrets
        except Exception:  # noqa: BLE001 - no secrets file locally
            value = None
    return str(value if value is not None else default).strip()


def _require(name: str, pattern: re.Pattern) -> str:
    value = _setting(name)
    if not value:
        raise ConfigError(
            f"{name} is not set. Add it to .env in the repo root (see .env.example), "
            "or to the app's secrets when deployed."
        )
    if not pattern.match(value):
        raise ConfigError(f"{name}={value!r} is not a valid BigQuery identifier.")
    return value


def project_id() -> str:
    return _require("GCP_PROJECT_ID", _PROJECT_RE)


def staging_dataset() -> str:
    return _require("BQ_STAGING_DATASET", _DATASET_RE)


def marts_dataset() -> str:
    """Where the fct_* / dim_* tables are. Defaults to the staging dataset's sibling, following
    dbt's custom-schema naming (dev_x_staging -> dev_x_marts, staging -> marts)."""
    if _setting("BQ_MARTS_DATASET"):
        return _require("BQ_MARTS_DATASET", _DATASET_RE)
    staging = staging_dataset()
    return "marts" if staging == "staging" else staging.replace("_staging", "_marts")


def ml_dataset() -> str:
    """Where the ML risk scores are (ml_risk_scores). The model writes to the ML owner's dataset
    until a production one exists."""
    if not _setting("BQ_ML_DATASET"):
        return "dev_bruce_ml"
    return _require("BQ_ML_DATASET", _DATASET_RE)


def genai_dataset() -> str:
    """Where the GenAI outputs are (restaurant_summaries). Defaults to the shared genai dataset."""
    if not _setting("BQ_GENAI_DATASET"):
        return "genai"
    return _require("BQ_GENAI_DATASET", _DATASET_RE)


def use_stub_inspections() -> bool:
    return _setting("USE_STUB_INSPECTIONS", "true").lower() in {"1", "true", "yes", "on"}


def table(name: str) -> str:
    """Fully qualified, backtick-quoted staging table, e.g. `proj.dataset.stg_311_requests`."""
    return f"`{project_id()}.{staging_dataset()}.{name}`"


def mart_table(name: str) -> str:
    """Fully qualified, backtick-quoted mart table, e.g. `proj.dataset.fct_inspections`."""
    return f"`{project_id()}.{marts_dataset()}.{name}`"


def ml_table(name: str) -> str:
    """Fully qualified, backtick-quoted ML table, e.g. `proj.dataset.ml_risk_scores`."""
    return f"`{project_id()}.{ml_dataset()}.{name}`"


def genai_table(name: str) -> str:
    """Fully qualified, backtick-quoted GenAI table, e.g. `proj.genai.restaurant_summaries`."""
    return f"`{project_id()}.{genai_dataset()}.{name}`"
