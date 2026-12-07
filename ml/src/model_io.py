"""Save and load model bundles (the hand-off between training and scoring).

A bundle is a dict saved with joblib to `<root>/<model_version>/model.joblib`:

    pipeline         fitted object with predict_proba(X) -> [n, 2]; X has exactly `feature_columns`
    feature_columns  list[str]
    model_version    str
    trained_through  str (YYYY-MM-DD, last inspection_date in the training data)
    target           str (what the model predicts)
    tier_cutoffs     {"high": float, "medium": float}  probability cutoffs, high >= medium
    metrics          dict (test-set metrics, logged by scoring)

`<root>/LATEST` holds the version scoring uses by default. A `metadata.json` next to `model.joblib`
repeats everything except the pipeline, so a person can see what a model is without unpickling it.

The same layout works in Cloud Storage: `upload_bundle_to_gcs(version, "gs://bucket/ml/artifacts")`
writes `gs://bucket/ml/artifacts/<version>/...` and `.../LATEST`, and `load_bundle_from_uri` reads it back.
google-cloud-storage is imported only when a gs:// URI is used.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Any

import joblib

from ml.src.config import ARTIFACT_DIR

log = logging.getLogger(__name__)

MODEL_FILE = "model.joblib"
METADATA_FILE = "metadata.json"
LATEST_FILE = "LATEST"
REQUIRED_KEYS = ("pipeline", "feature_columns", "model_version", "trained_through", "target", "tier_cutoffs", "metrics")
VALID_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_bundle(bundle: dict[str, Any]) -> None:
    """Raise ValueError if the bundle is missing keys or has unusable values."""
    if not isinstance(bundle, dict):
        raise ValueError(f"Model bundle must be a dict, got {type(bundle).__name__}")
    missing = [k for k in REQUIRED_KEYS if k not in bundle]
    if missing:
        raise ValueError(f"Model bundle is missing keys: {missing}")
    if not hasattr(bundle["pipeline"], "predict_proba"):
        raise ValueError("bundle['pipeline'] has no predict_proba()")
    cols = bundle["feature_columns"]
    if not cols or not all(isinstance(c, str) for c in cols) or len(set(cols)) != len(cols):
        raise ValueError("bundle['feature_columns'] must be a non-empty list of unique column names")
    _check_version(bundle["model_version"])
    cut = bundle["tier_cutoffs"]
    if not isinstance(cut, dict) or not {"high", "medium"} <= set(cut):
        raise ValueError("bundle['tier_cutoffs'] must have 'high' and 'medium'")
    if not 0.0 <= float(cut["medium"]) <= float(cut["high"]) <= 1.0:
        raise ValueError(f"tier_cutoffs must satisfy 0 <= medium <= high <= 1, got {cut}")


def _check_version(version: str) -> None:
    if not isinstance(version, str) or not VALID_VERSION.match(version):
        raise ValueError(f"Invalid model_version {version!r} (letters, digits, '.', '_', '-' only)")


def _metadata(bundle: dict[str, Any]) -> dict[str, Any]:
    meta = {k: v for k, v in bundle.items() if k != "pipeline"}
    return json.loads(json.dumps(meta, default=str))  # make it JSON-safe (dates, numpy numbers)


def save_bundle(bundle: dict[str, Any], version: str, root: Path | str = ARTIFACT_DIR,
                set_latest: bool = True) -> Path:
    """Write `<root>/<version>/model.joblib` (+ metadata.json) and, by default, point LATEST at it.

    `bundle["model_version"]` is set to `version` if absent; if present it must match.
    Returns the bundle directory.
    """
    _check_version(version)
    bundle = dict(bundle)
    if bundle.setdefault("model_version", version) != version:
        raise ValueError(f"bundle['model_version']={bundle['model_version']!r} does not match version={version!r}")
    validate_bundle(bundle)
    out = Path(root) / version
    out.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, out / MODEL_FILE)
    (out / METADATA_FILE).write_text(json.dumps(_metadata(bundle), indent=2), encoding="utf-8")
    if set_latest:
        (Path(root) / LATEST_FILE).write_text(version + "\n", encoding="utf-8")
    log.info("Saved model %s to %s%s", version, out, " (now LATEST)" if set_latest else "")
    return out


def latest_version(root: Path | str = ARTIFACT_DIR) -> str:
    path = Path(root) / LATEST_FILE
    if not path.exists():
        raise FileNotFoundError(f"No {path}: train a model (save_bundle) or pass a model version")
    version = path.read_text(encoding="utf-8").strip()
    _check_version(version)
    return version


def load_bundle(version: str | None = None, root: Path | str = ARTIFACT_DIR) -> dict[str, Any]:
    """Load `<root>/<version>/model.joblib` (version defaults to the one in LATEST) and validate it."""
    version = version or latest_version(root)
    _check_version(version)
    return _load_file(Path(root) / version / MODEL_FILE, expected_version=version)


def _load_file(path: Path, expected_version: str | None = None) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Model file not found: {path}")
    bundle = joblib.load(path)
    validate_bundle(bundle)
    if expected_version and bundle["model_version"] != expected_version:
        raise ValueError(f"{path} holds model_version {bundle['model_version']!r}, expected {expected_version!r}")
    return bundle


# ---------- Cloud Storage (optional) ----------

def _split_gs(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError(f"Not a gs:// URI: {uri}")
    bucket, _, prefix = uri[len("gs://"):].partition("/")
    return bucket, prefix.strip("/")


def _storage_client(storage_client=None):
    if storage_client is not None:
        return storage_client
    try:
        from google.cloud import storage
    except ImportError as exc:  # optional dependency
        raise ImportError("gs:// model URIs need google-cloud-storage: pip install google-cloud-storage") from exc
    return storage.Client()


def upload_bundle_to_gcs(version: str, uri: str, root: Path | str = ARTIFACT_DIR, set_latest: bool = True,
                         storage_client=None) -> str:
    """Copy `<root>/<version>/*` to `<uri>/<version>/` and (by default) write `<uri>/LATEST`.

    `uri` is the artifacts *root*, e.g. gs://my-bucket/ml/artifacts. Returns the model file's URI.
    """
    _check_version(version)
    src = Path(root) / version
    if not (src / MODEL_FILE).exists():
        raise FileNotFoundError(f"Nothing to upload: {src / MODEL_FILE} does not exist")
    bucket_name, prefix = _split_gs(uri)
    bucket = _storage_client(storage_client).bucket(bucket_name)
    base = f"{prefix}/{version}" if prefix else version
    for f in sorted(p for p in src.iterdir() if p.is_file()):
        bucket.blob(f"{base}/{f.name}").upload_from_filename(str(f))
    if set_latest:
        bucket.blob(f"{prefix}/{LATEST_FILE}" if prefix else LATEST_FILE).upload_from_string(version + "\n")
    model_uri = f"gs://{bucket_name}/{base}/{MODEL_FILE}"
    log.info("Uploaded model %s to %s", version, model_uri)
    return model_uri


def load_bundle_from_uri(uri: str, version: str | None = None, storage_client=None) -> dict[str, Any]:
    """Load a bundle from a URI (gs:// or a local path).

    - `.../model.joblib`: that file (`version`, if given, must match the bundle).
    - anything else: an artifacts root laid out like ARTIFACT_DIR (`<uri>/LATEST`, `<uri>/<version>/model.joblib`).
    """
    if not uri.startswith("gs://"):
        path = Path(uri)
        return _load_file(path, version) if path.suffix == ".joblib" else load_bundle(version, root=path)

    bucket_name, prefix = _split_gs(uri)
    bucket = _storage_client(storage_client).bucket(bucket_name)
    if prefix.endswith(".joblib"):
        blob_name = prefix
    else:
        if not version:
            latest = f"{prefix}/{LATEST_FILE}" if prefix else LATEST_FILE
            version = bucket.blob(latest).download_as_text().strip()
        _check_version(version)
        blob_name = f"{prefix}/{version}/{MODEL_FILE}" if prefix else f"{version}/{MODEL_FILE}"
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / MODEL_FILE
        bucket.blob(blob_name).download_to_filename(str(local))
        log.info("Downloaded gs://%s/%s", bucket_name, blob_name)
        return _load_file(local, version)
