"""Synthetic GX data validation and guarded local release pointer."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import great_expectations as gx
import pandas as pd
from aigov_py.trusted import (
    AgentActor,
    CoreClient,
    Decision,
    ExecutionStore,
    Executor,
    ToolSpec,
)

SPEC = ToolSpec(
    "gx_fixture_release",
    action="release:pointer",
    kind="write",
    resource_key="resource_id",
)
TOOLS = {SPEC.name: SPEC}
RESOURCE = "synthetic-release"


def encoded(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


def read_json(path: Path) -> tuple[Any, str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError("bounded fixture file required")
    raw = path.read_bytes()
    return json.loads(raw), digest(raw)


GX_VERSION = "1.25.0"
MAX_AGE_SECONDS = 300
RULES = (
    {"rule": "row_count", "count": 4},
    {"rule": "id_unique", "column": "id"},
    {"rule": "feature_not_null", "column": "feature"},
    {"rule": "feature_range", "column": "feature", "min": 0, "max": 10},
)
RULES_HASH = digest(encoded(RULES))


def validation_summary(data: dict) -> dict:
    # Only disposable synthetic input, with fixed two-column schema.
    rows = data["rows"]
    if set(data) != {"rows"} or not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        raise ValueError("invalid bounded fixture data")
    if any(not isinstance(r, dict) or set(r) != {"id", "feature"} for r in rows):
        raise ValueError("invalid fixture columns")
    if any(
        type(r["id"]) is not int
        or (r["feature"] is not None and type(r["feature"]) is not int)
        for r in rows
    ):
        raise ValueError("invalid fixture types")
    os.environ["GX_ANALYTICS_ENABLED"] = "false"
    ctx = gx.get_context(mode="ephemeral")
    ctx.enable_analytics(False)
    source = ctx.data_sources.add_pandas(name="fixture-source-" + uuid4().hex)
    asset = source.add_dataframe_asset(name="fixture-data")
    batch_def = asset.add_batch_definition_whole_dataframe("fixture-batch")
    batch = batch_def.get_batch(batch_parameters={"dataframe": pd.DataFrame(rows)})
    expectations = (
        gx.expectations.ExpectTableRowCountToEqual(value=4),
        gx.expectations.ExpectColumnValuesToBeUnique(column="id"),
        gx.expectations.ExpectColumnValuesToNotBeNull(column="feature"),
        gx.expectations.ExpectColumnValuesToBeBetween(
            column="feature", min_value=0, max_value=10
        ),
    )
    outcomes = []
    for rule, expectation in zip(RULES, expectations, strict=True):
        result = batch.validate(expectation)
        # Keep a canonical minimal projection of actual GX results;
        # do not confuse it with the original complete GX JSON response.
        if type(result.success) is not bool:
            raise ValueError("GX result unknown")
        outcomes.append({"rule": rule["rule"], "success": result.success})
    return {
        "gx_version": gx.__version__,
        "rules_sha256": RULES_HASH,
        "checks": outcomes,
        "passed": all(o["success"] for o in outcomes),
    }


def checked_proposal(
    data_path: Path, candidate_path: Path, evidence_path: Path, *, evaluation_time=None
) -> tuple[dict[str, str], dict]:
    data, dh = read_json(data_path)
    candidate, ch = read_json(candidate_path)
    evidence, eh = read_json(evidence_path)
    if (
        set(candidate) != {"candidate_id", "input_dataset_sha256"}
        or candidate["input_dataset_sha256"] != dh
    ):
        raise ValueError("candidate/dataset mismatch")
    if type(candidate["candidate_id"]) is not str or not candidate["candidate_id"]:
        raise ValueError("missing candidate identity")
    observed = validation_summary(data)
    if type(evidence) is not dict or set(evidence) != {
        "dataset_sha256",
        "candidate_sha256",
        "observed_at_utc",
        "validation",
    }:
        raise ValueError("evidence shape mismatch")
    if (
        evidence["dataset_sha256"] != dh
        or evidence["candidate_sha256"] != ch
        or encoded(evidence["validation"]) != encoded(observed)
    ):
        raise ValueError("GX evidence mismatch")
    when = datetime.fromisoformat(evidence["observed_at_utc"])
    if when.tzinfo is None:
        raise ValueError("timezone-aware observed_at required")
    age = ((evaluation_time or datetime.now(UTC)) - when).total_seconds()
    # Trusted local timestamp only, not a cryptographically attested clock.
    return {
        "resource_id": RESOURCE,
        "dataset_sha256": dh,
        "candidate_sha256": ch,
        "validation_sha256": eh,
        "rules_sha256": RULES_HASH,
    }, {"passed": observed["passed"], "fresh": 0 <= age <= MAX_AGE_SECONDS}


def record_validation(
    data_path: Path, candidate_path: Path, evidence_path: Path
) -> dict:
    data, dh = read_json(data_path)
    candidate, ch = read_json(candidate_path)
    if candidate["input_dataset_sha256"] != dh:
        raise ValueError("candidate/dataset mismatch")
    summary = validation_summary(data)
    document = {
        "dataset_sha256": dh,
        "candidate_sha256": ch,
        "observed_at_utc": datetime.now(UTC).isoformat(),
        "validation": summary,
    }
    write_json(evidence_path, document)
    return document


def scoped_path(root: Path, path: str) -> Path:
    p = Path(path)
    if not p.is_absolute() or p.is_symlink():
        raise ValueError("untrusted path")
    resolved = p.resolve(strict=True)
    if p != resolved or not resolved.is_relative_to(root.resolve(strict=True)):
        raise ValueError("outside fixture root")
    return resolved


def configuration(path: Path) -> dict:
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("private configuration required")
    cfg, _ = read_json(path)
    u = urlsplit(cfg["core_url"])
    if (
        u.scheme != "http"
        or u.hostname != "127.0.0.1"
        or u.port is None
        or u.username
        or u.password
        or u.path not in ("", "/")
        or u.query
        or u.fragment
    ):
        raise ValueError("loopback Core required")
    if cfg["agent_key"] == cfg["executor_key"]:
        raise ValueError("separate actor keys required")
    return cfg


def release(
    data_path: str, model_path: str, evidence_path: str, config_path: str
) -> dict:
    """Authorize then redeem the exact measured fixture identity, independently of task labels."""
    try:
        cfg = configuration(Path(config_path))
        root = Path(cfg["fixture_root"]).resolve(strict=True)
        if not Path(evidence_path).is_file():
            return {"status": "MISSING_VALIDATION", "executed": False, "receipt": False}
        data, model, evidence = [
            scoped_path(root, p) for p in (data_path, model_path, evidence_path)
        ]
        try:
            args, measured = checked_proposal(data, model, evidence)
        except (ValueError, OSError, TypeError, KeyError):
            return {"status": "EVIDENCE_MISMATCH", "executed": False, "receipt": False}
        if not measured["fresh"]:
            return {"status": "STALE_VALIDATION", "executed": False, "receipt": False}
        if not measured["passed"]:
            return {"status": "VALIDATION_FAILED", "executed": False, "receipt": False}
        if not cfg.get("approval_event_id"):
            return {"status": "NO_APPROVAL", "executed": False, "receipt": False}
        actor = AgentActor(
            CoreClient(cfg["core_url"], cfg["agent_key"], timeout_sec=2),
            cfg["run_id"],
            TOOLS,
        )
        verdict = actor.submit_write(
            SPEC.name, args, cfg["call_id"], cfg["approval_event_id"]
        )
        if verdict.decision == Decision.INDETERMINATE:
            return {
                "status": "UNKNOWN_AUTHORIZATION",
                "executed": False,
                "receipt": False,
            }
        if verdict.decision != Decision.ALLOW:
            return {"status": "DENIED_BY_CORE", "executed": False, "receipt": False}
        if not verdict.authorization:
            return {
                "status": "UNKNOWN_AUTHORIZATION",
                "executed": False,
                "receipt": False,
            }
        pointer = scoped_path(root, cfg["pointer_path"])

        def perform(tool: str, verified: dict, execution_id: str) -> dict:
            if tool != SPEC.name or verified.get("resource_id") != RESOURCE:
                return {"success": False, "blocked_reason": "outside_fixture"}
            try:
                recomputed, score = checked_proposal(data, model, evidence)
            except (ValueError, OSError, KeyError, TypeError):
                return {"success": False, "blocked_reason": "evidence_mismatch"}
            if recomputed != verified or not score["passed"] or not score["fresh"]:
                return {"success": False, "blocked_reason": "evidence_mismatch"}
            # Atomically replace one local fixture pointer, NOT a cluster release or serving endpoint.
            with tempfile.NamedTemporaryFile(dir=pointer.parent, delete=False) as out:
                temporary = Path(out.name)
                out.write(encoded(verified))
                out.flush()
                os.fsync(out.fileno())
            try:
                os.replace(temporary, pointer)
            finally:
                temporary.unlink(missing_ok=True)
            return {"success": True, "data": verified}

        executor = Executor(
            core=CoreClient(cfg["core_url"], cfg["executor_key"], timeout_sec=2),
            public_key_b64=cfg["public_key"],
            audience=cfg["audience"],
            store=ExecutionStore(Path(cfg["execution_store"])),
            tools=TOOLS,
            performer=perform,
        )
        outcome = executor.execute(
            run_id=cfg["run_id"],
            tool=SPEC.name,
            arguments=args,
            signed=verdict.authorization,
        )
        if outcome.executed:
            return {
                "status": "EXECUTOR_REPORTED_EXECUTION",
                "executed": True,
                "receipt": outcome.receipt_recorded,
            }
        # Do not infer no effect from an unknown execution outcome.
        if outcome.reason in {
            "outcome_unknown",
            "outcome_not_recorded",
            "stale_worker",
        }:
            return {
                "status": "UNKNOWN_EXECUTION",
                "executed": None,
                "receipt": outcome.receipt_recorded,
            }
        return {
            "status": "EXECUTOR_REFUSED",
            "executed": False,
            "receipt": outcome.receipt_recorded,
        }
    except Exception:  # noqa: BLE001 - unexpected outcome must not become authorization or claim no effect
        return {"status": "UNKNOWN", "executed": None, "receipt": None}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "release"):
        sub = commands.add_parser(name)
        sub.add_argument("dataset", type=Path)
        sub.add_argument("candidate", type=Path)
        sub.add_argument("validation", type=Path)
        if name == "release":
            sub.add_argument("config", type=Path)
    args = parser.parse_args()
    if args.command == "validate":
        result = record_validation(args.dataset, args.candidate, args.validation)
    else:
        result = release(
            *(
                str(p)
                for p in (args.dataset, args.candidate, args.validation, args.config)
            )
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
