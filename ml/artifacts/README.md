# Model artifacts

Not tracked in git (see `ml/.gitignore`); only this README and `.gitkeep` are.

```
ml/artifacts/
  LATEST                      # text file: the model_version scoring uses by default
  <model_version>/
    model.joblib              # dict: pipeline, feature_columns, model_version, trained_through,
                              #       target, tier_cutoffs {high, medium}, metrics
    metadata.json             # the same minus the pipeline, human-readable
```

Write with `ml.src.model_io.save_bundle(bundle, version)`; read with `load_bundle(version=None)`.
For Airflow, publish to Cloud Storage with `upload_bundle_to_gcs(version, "gs://<bucket>/ml/artifacts")`
and set `ML_MODEL_URI` to that root (scoring then reads `<root>/LATEST`).
