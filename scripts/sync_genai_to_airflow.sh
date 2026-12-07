#!/usr/bin/env bash
# Copy the genai code into airflow/include/genai/ so the Astro image (which only ships airflow/) can import it.
# Run from anywhere before `astro dev start` / `astro deploy`, and again whenever genai/src or genai/prompts change:
#
#   bash scripts/sync_genai_to_airflow.sh
#
# Copies genai/src/*.py and genai/prompts/* (the prompts and the tag override table are read at import time).
# No data, outputs, .env or keys are copied. airflow/include/genai/ is gitignored: it is a build artifact.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/genai"
DEST="$ROOT/airflow/include/genai"

rm -rf "$DEST"
mkdir -p "$DEST/src" "$DEST/prompts"

cp "$SRC"/src/*.py "$DEST/src/"
cp "$SRC"/prompts/* "$DEST/prompts/"

echo "Synced genai/ -> $DEST"
find "$DEST" -type f | sed "s|$ROOT/||" | sort
