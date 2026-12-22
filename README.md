# AIGov × Great Expectations — local data-quality release reference

This is a standalone synthetic integration of two public open-source components, not an official GX feature or endorsed integration.

Newly authored code is AGPL-3.0-only; existing dependency licenses remain unchanged. Implementation and verification were AI-assisted and have not been independently evaluated.

## Runbook and boundary

1. A tiny generated local pandas dataset has two fields, ID and feature. The reference creates an ephemeral GX context, with analytics disabled, then a Data Source, Data Asset, and whole-dataframe Batch. It evaluates four native Great Expectations expectations via `Batch.validate`: exactly four rows, unique IDs, non-null feature, and feature values in [0, 10]. The candidate artifact is a **synthetic release manifest** linking the observed dataset digest; it is not a trained model.
2. The validation CLI writes a bounded canonical JSON document with GX version, hash of the fixed local rule specification, native GX per-expectation Boolean results, aggregate status, dataset and candidate manifest SHA-256, and fixture-clock observation time. This is a minimal projection of native GX output, not the complete GX result schema or cryptographic GX attestation. The fixture compares results against independently calculated Boolean expectations.
3. A separate simulated operator approves the exact resource, dataset, candidate, validation document and rule specification digests through native AIGov Core. The fixture does not give the release process the approving actor's credentials. For negative controls the operator provisionally approves even failed or stale evidence, solely to show that approval cannot override the local evidence requirement.
4. The release CLI independently reruns the same four native GX checks against candidate-linked data, checks evidence consistency and a 300-second local timestamp window, obtains actual Core authorization, and redeems the signed authorization through the public SDK Executor. The performer rechecks the proposal and validation immediately before attempting to replace one disposable local JSON release pointer. Core receipt/status is separate from target effect: tests independently read the actual pointer before and after each CLI invocation.

The GX validation itself is not authorization. Merely repeating successful checks on different bytes or refreshing the validation artifact does not carry forward an existing approval.

## Reproduction

Pinned [Great Expectations GX Core 1.25.0](https://github.com/fivetran/great_expectations/tree/f24de74468d697a8ca074fe9e91e0661c4cd89a2), Apache-2.0 (tag object c6fdf8664b3ff18b22483c1cf027ca2a78b656ce; source commit f24de74468d697a8ca074fe9e91e0661c4cd89a2), [AIGov Core native revision 296fc39571f77113e5ef5fee9c41a51b729d9056](https://github.com/AIGovDev/aigov-core/tree/296fc39571f77113e5ef5fee9c41a51b729d9056), AGPL-3.0 at this revision, SDK 0.4.0rc1, pandas 3.1.2, Python 3.12.2, Rust 1.100.1, PostgreSQL 18.7. See tested dependency versions in `requirements-tested.txt`.

Build pinned public Core separately and use a disposable non-root local PostgreSQL toolchain:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-tested.txt
.venv/bin/python -m pip install --no-deps -e /path/to/aigov-core/python
(cd /path/to/aigov-core/rust && cargo build --locked --bin aigov_audit)
GX_ANALYTICS_ENABLED=false \
AIGOV_TEST_CORE_BINARY=/path/to/aigov-core/rust/target/debug/aigov_audit \
AIGOV_TEST_PG_BIN=/path/to/postgresql/bin \
.venv/bin/python -m pytest -xq -s
```

The integration suite invokes the actual CLI:
```sh
python reference.py validate /absolute/path/dataset.json /absolute/path/candidate.json /absolute/path/validation.json
python reference.py release /absolute/path/dataset.json /absolute/path/candidate.json /absolute/path/validation.json /absolute/path/private-config.json
```
Only use the release command with disposable fixtures and a fixture-local operator-created config; see `approval_fixture` in the tests. The CLI reports a JSON result; denial is encoded in the status, not a nonzero process exit. Do not equate exit zero with an authorized action. Test directories may retain generated fixture data, fixture keys, ledgers and DB files; do not publish those directories. This package contains source and a case-level result summary only. Package installation uses public package access; test execution needs only locally generated data and loopback native Core/PostgreSQL. No cloud API or model service is required.

## Limits

The local wrapper assumes trusted fixture code, input paths, simulator clock and actors. The timestamp is fixture metadata checked against the local clock, not a trusted external timestamp; stale and future cases are simulated timestamp controls, not evidence of production expiry semantics. Revalidation and file rename are not one atomic distributed transaction; direct writers can bypass the wrapper, and concurrent mutations between check and effect are not excluded. GX checks only four tiny deterministic data conditions; passing does not prove general data quality, data provenance/completeness, fitness, privacy, fairness, model evaluation, legal compliance or production authorization security. The JSON manifest is not a trained model artifact; local pointer replacement is not registration, serving, deployment, or a customer system.

The public [AIGov HTTP API reference](https://govbase.dev/docs/api-reference) documents evidence intake, integrity verification and derived summaries, and the [governance model](https://govbase.dev/docs/governance-model) distinguishes integrity from evidence completeness. This reference uses public Core authorization and verifies its run ledger through the official SDK. It does **not** call or test the distinct proprietary AIGov Compliance Engine, its evidence intake or summary, a hosted service, or combined Core/CE workflows. Do not infer CE integration from API catalogue similarities. No CE source or proprietary materials are included.

## Relationship to Great Expectations

This is an external reference, not an upstream contribution or official GX example. See the [GX contribution guide](https://github.com/fivetran/great_expectations/blob/develop/CONTRIBUTING.md) and [Discussions](https://github.com/fivetran/great_expectations/discussions) for upstream paths. No code has been transferred to upstream.

## Validation — 22 December 2026

Final run: **15 passed in 33.96s**. Eleven integrated release-CLI cases with actual native GX and signed Core: one approved pointer mutation with receipt, and ten controls independently observed unchanged with no execution receipt (failed, stale, future timestamp, refresh after approval, changed result, missing result, different passing data, distinct passing candidate and result, missing approval, unavailable Core). Every Core run ledger was verified. Four additional actual validation-CLI cases separately triggered the expected rule failure (row count, duplicate IDs, null feature, out-of-range feature). Ruff lint and format checks passed. See `results.json` for the scoped case results.
