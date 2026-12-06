#!/usr/bin/env bash
# Copy the ml package into airflow/include/ml/ so the Astro image (which only ships airflow/) can import it.
# Run from anywhere before `astro dev start` / `astro deploy`, and again whenever ml/src, ml/sql or the model change:
#
#   bash scripts/sync_ml_to_airflow.sh
#
# Copies: ml/__init__.py, ml/src/*.py, ml/sql/*.sql, and the LATEST model (ml/artifacts/LATEST + its folder)
# if one exists locally. In production the DAG loads the model from ML_MODEL_URI (GCS) instead; the local copy
# is the fallback when ML_MODEL_URI is unset. airflow/include/ml/ is gitignored: it is a build artifact.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/ml"
DEST="$ROOT/airflow/include/ml"

rm -rf "$DEST"
mkdir -p "$DEST/src" "$DEST/sql" "$DEST/artifacts"

cp "$SRC/__init__.py" "$DEST/__init__.py"
cp "$SRC"/src/*.py "$DEST/src/"
if compgen -G "$SRC/sql/*.sql" > /dev/null; then
  cp "$SRC"/sql/*.sql "$DEST/sql/"
fi

if [[ -f "$SRC/artifacts/LATEST" ]]; then
  VERSION="$(tr -d '[:space:]' < "$SRC/artifacts/LATEST")"
  if [[ -d "$SRC/artifacts/$VERSION" ]]; then
    cp "$SRC/artifacts/LATEST" "$DEST/artifacts/LATEST"
    cp -r "$SRC/artifacts/$VERSION" "$DEST/artifacts/$VERSION"
    echo "Copied model $VERSION"
  else
    echo "WARNING: ml/artifacts/LATEST names $VERSION but ml/artifacts/$VERSION is missing; no model copied" >&2
  fi
else
  echo "No local model (ml/artifacts/LATEST); the DAG must get it from ML_MODEL_URI"
fi

echo "Synced ml/ -> $DEST"
find "$DEST" -type f | sed "s|$ROOT/||" | sort
