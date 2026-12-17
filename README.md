# Delivery ledger

One JSON file for each run attempt of the workflows that write stage records
(`runs/<workflow>/<year>/<month>/<run id>-<attempt>.json`, schema 1).
`common/delivery/ledger.py` on `main` writes this branch and defines the
fields. Do not edit it by hand.
