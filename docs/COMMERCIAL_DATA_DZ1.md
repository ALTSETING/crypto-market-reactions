# CMR commercial data foundation — DZ1

## Scope
An isolated, standard-library Python collector and source-policy gate. No production
website, existing API, database, payments, EMI or legacy datasets are changed.

BLS Public Data API v1 needs no key and supports up to 25 series and 10 years per
query (25 daily requests, subject to provider limits). This collector uses one
POST per explicit run; it does not bypass limits or rotate endpoints. It requests
nine series: headline/core CPI (SA and NSA), payroll employment, unemployment,
hourly earnings, final-demand PPI and JOLTS job openings.

- API: https://www.bls.gov/developers/api_signature.htm
- Limits: https://www.bls.gov/developers/api_faqs.htm
- Public domain policy: https://www.bls.gov/opub/copyright-information.htm
- API terms: https://www.bls.gov/developers/termsOfService.htm

Source attribution and the retrieval timestamp travel with each archive. The
required disclaimer is included. Only official BLS numeric series are qualified.
The gate distinguishes collection, free display and redistribution; future
display-only integrations must not grant redistribution rights. Unknown sources
are denied. Set CMR_DISABLED_SOURCES=bls to stop new BLS captures in this module.
This is not yet a production-wide publication kill switch.

## Run
From the repository root, using Python 3.10+:

    python -m cmr_data.bls --output-dir data/cmr_commercial/bls
    python -m cmr_data.bls --start-year 2017 --end-year 2026 --output-dir data/cmr_commercial/bls
    python -m unittest discover -s tests -p test_cmr_data.py -v

Use valid years (maximum ten inclusive); do not exceed the daily request limit.
Archives are ignored by Git under data/cmr_commercial/. Keep production archives
in private server storage. Each successful run writes a new complete JSON
snapshot with original response, hash, observation date, native values/units,
seasonal-adjustment status and BLS footnotes. Missing values are null, not zero.
A partial, failed or unexpected response is rejected; no snapshot is published.

## Evidence boundary
BLS time-series responses contain current-vintage observations, NOT verified
historical first-release actuals, consensus, surprise, release timestamps or
release-time latency. The archive establishes when CMR observed the values,
not when a value originally became public. Payroll values are employment levels,
not monthly payroll surprises. CPI/PPI values are index levels, not reported
inflation percentages. No consensus is synthesized. Captures over time can
support revision comparisons but no history before collection is claimed.

## Next gate
1. Run the tests and a real BLS acquisition from the deployment host; verify all
   nine series, attribution and timestamp. Record failures honestly.
2. Add official release calendar/press-release archives with original values,
   revisions and release timestamps, then BEA/DOL/Fed.
3. Build private storage, provenance-aware API, source-level publication switches,
   authenticated per-customer entitlements, and a public FREE macro view.
4. Qualify authorized third-party display integrations separately. Do not expose
   raw market or consensus data through paid or public CMR endpoints unless
   the required rights are established.

No paid data license has been purchased and no scheduled collection or deployment
is enabled by this change.
