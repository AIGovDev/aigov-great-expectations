"""Native GX + Core signed executor integration on disposable fixtures."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import great_expectations as gx
import pytest
from aigov_py.trusted import (
    AgentActor,
    ApproverActor,
    CoreClient,
    Decision,
    build_policy_document,
    migrate,
    provision,
)

from reference import (
    RESOURCE,
    SPEC,
    TOOLS,
    checked_proposal,
    read_json,
    record_validation,
    validation_summary,
    write_json,
)

CORE_PIN = "296fc39571f77113e5ef5fee9c41a51b729d9056"


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def command(*args):
    subprocess.run(
        args,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=90,
    )


@pytest.fixture(scope="module")
def local_core(tmp_path_factory):
    root = tmp_path_factory.mktemp("gx-core")
    binary = Path(os.environ["AIGOV_TEST_CORE_BINARY"]).resolve(strict=True)
    pg = Path(os.environ["AIGOV_TEST_PG_BIN"]).resolve(strict=True)
    pg_port, core_port = port(), port()
    data = root / "pg"
    command(
        str(pg / "initdb"),
        "-D",
        str(data),
        "-A",
        "trust",
        "-U",
        "postgres",
        "--no-locale",
        "-E",
        "UTF8",
    )
    command(
        str(pg / "pg_ctl"),
        "-D",
        str(data),
        "-l",
        str(root / "postgres.log"),
        "-o",
        f"-h 127.0.0.1 -p {pg_port} -c unix_socket_directories=''",
        "-w",
        "start",
    )
    proc = None
    try:
        now = datetime.now(UTC)
        created, expires = (
            (now - timedelta(minutes=5)).isoformat(),
            (now + timedelta(days=1)).isoformat(),
        )
        identity = "operator@synthetic.example"
        policy = build_policy_document(
            policy_id="gx-synthetic",
            issuer_id="gx-fixture",
            issuer_display_name="Synthetic fixture",
            created_at_utc=created,
            read_tools=[],
            write_tools=[SPEC.name],
            approvers=[identity],
            approval_max_age_seconds=300,
        )
        built = provision(
            root,
            tenant="gx-synthetic",
            approvers={"operator": identity},
            agent_identity="agent:gx",
            executor_identity="executor:gx",
            policy_document=policy,
            policy_issuer_id="gx-fixture",
            policy_signer="fixture-only",
            policy_created_at_utc=created,
            policy_expires_at_utc=expires,
            auth_ttl_seconds=120,
        )
        ledger = root / "ledger"
        ledger.mkdir()
        url = f"http://127.0.0.1:{core_port}"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "RUST_LOG": "warn",
            **built["env"],
            "AIGOV_BIND": f"127.0.0.1:{core_port}",
            "AIGOV_DATABASE_URL": f"postgresql://postgres@127.0.0.1:{pg_port}/postgres",
            "AIGOV_LEDGER_DIR": str(ledger),
        }
        with (root / "core.log").open("w") as stream:
            proc = subprocess.Popen(
                [str(binary)],
                cwd=root,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        for _ in range(120):
            if proc.poll() is not None:
                pytest.fail("native Core startup failed")
            try:
                with urllib.request.urlopen(url + "/health", timeout=1) as response:
                    health = json.load(response)
                break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.fail("Core health timeout")
        assert health["build_revision"] == CORE_PIN
        yield url, built["state"], identity
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        command(str(pg / "pg_ctl"), "-D", str(data), "-m", "fast", "-w", "stop")


def approval_fixture(local_core, tmp_path, expected, scenario):
    url, state, identity = local_core
    pointer = tmp_path / "release.json"
    write_json(pointer, {"resource_id": RESOURCE, "candidate_sha256": "initial"})
    store = tmp_path / "executor.sqlite"
    migrate(store, backup_dir=None)
    run, call = "gx-run-" + uuid4().hex, "gx-call-" + uuid4().hex
    agent = AgentActor(CoreClient(url, state["keys"]["agent"]), run, TOOLS)
    approver = ApproverActor(
        CoreClient(url, state["keys"]["operator"]), identity, TOOLS
    )
    request = agent.request_approval(SPEC.name, expected, call)
    assert request.decision == Decision.ALLOW and request.event_id
    approved = approver.decide(
        run_id=run,
        request=request,
        tool=SPEC.name,
        args=expected,
        tool_call_id=call,
        approve=True,
    )
    assert approved.decision == Decision.ALLOW and approved.event_id
    cfg = {
        "core_url": f"http://127.0.0.1:{port()}" if scenario == "unavailable" else url,
        "run_id": run,
        "call_id": call,
        "approval_event_id": None if scenario == "no_approval" else approved.event_id,
        "agent_key": state["keys"]["agent"],
        "executor_key": state["keys"]["executor"],
        "public_key": state["authorization_public_key"],
        "audience": state["executor_audience"],
        "fixture_root": str(tmp_path),
        "pointer_path": str(pointer),
        "execution_store": str(store),
    }
    path = tmp_path / "config.json"
    path.touch(mode=0o600)
    write_json(path, cfg)
    return path, pointer, agent, run


def generate(tmp_path, *, failed=False, new=False):
    data = tmp_path / "dataset.json"
    candidate = tmp_path / "candidate.json"
    evidence = tmp_path / "validation.json"
    write_json(
        data,
        {
            "rows": [
                {"id": i, "feature": -1 if i == 2 and failed else i + int(new)}
                for i in range(4)
            ]
        },
    )
    _, dh = read_json(data)
    write_json(
        candidate,
        {
            "candidate_id": "candidate-b" if new else "candidate-a",
            "input_dataset_sha256": dh,
        },
    )
    record_validation(data, candidate, evidence)
    return data, candidate, evidence


@pytest.mark.parametrize(
    "scenario,status",
    [
        ("approved", "EXECUTOR_REPORTED_EXECUTION"),
        ("failed", "VALIDATION_FAILED"),
        ("stale", "STALE_VALIDATION"),
        ("future", "STALE_VALIDATION"),
        ("refresh_after_approval", "DENIED_BY_CORE"),
        ("tampered_result", "EVIDENCE_MISMATCH"),
        ("missing_result", "MISSING_VALIDATION"),
        ("different_data", "EVIDENCE_MISMATCH"),
        ("different_candidate", "DENIED_BY_CORE"),
        ("no_approval", "NO_APPROVAL"),
        ("unavailable", "UNKNOWN_AUTHORIZATION"),
    ],
)
def test_gx_to_signed_local_release(local_core, tmp_path, scenario, status):
    assert gx.__version__ == "1.25.0"
    paths = generate(tmp_path, failed=scenario == "failed")
    evidence, _ = read_json(paths[2])
    expected, measured = checked_proposal(*paths)
    assert measured["passed"] == (scenario != "failed")
    # Independent check of exact synthetic rows/rule outcomes, not a substitute for GX.
    rows, _ = read_json(paths[0])
    rows = rows["rows"]
    assert evidence["validation"]["checks"] == [
        {"rule": "row_count", "success": len(rows) == 4},
        {"rule": "id_unique", "success": len({r["id"] for r in rows}) == len(rows)},
        {
            "rule": "feature_not_null",
            "success": all(r["feature"] is not None for r in rows),
        },
        {
            "rule": "feature_range",
            "success": all(0 <= r["feature"] <= 10 for r in rows),
        },
    ]
    if scenario in ("stale", "future"):
        evidence["observed_at_utc"] = (
            datetime.now(UTC) - timedelta(seconds=301 if scenario == "stale" else -60)
        ).isoformat()
        write_json(paths[2], evidence)
        expected, score = checked_proposal(*paths)
        assert not score["fresh"] and score["passed"]
    cfg, pointer, agent, run = approval_fixture(
        local_core, tmp_path, expected, scenario
    )
    before, _ = read_json(pointer)
    if scenario == "tampered_result":
        evidence["validation"]["checks"][0]["success"] = False
        write_json(paths[2], evidence)
    elif scenario == "refresh_after_approval":
        record_validation(*paths)
        refreshed, score = checked_proposal(*paths)
        assert refreshed != expected and score["passed"] and score["fresh"]
    elif scenario == "missing_result":
        paths[2].unlink()
    elif scenario == "different_data":
        # Both datasets meet GX rules; old evidence still cannot justify these changed bytes.
        data_document = {"rows": [{"id": i, "feature": i + 1} for i in range(4)]}
        write_json(paths[0], data_document)
        _, dh = read_json(paths[0])
        write_json(
            paths[1], {"candidate_id": "candidate-a", "input_dataset_sha256": dh}
        )
        assert validation_summary(data_document)["passed"]
    elif scenario == "different_candidate":
        paths = generate(tmp_path, new=True)
        changed, score = checked_proposal(*paths)
        assert changed != expected and score["passed"] and score["fresh"]
    process = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("reference.py")),
            "release",
            *(str(p) for p in paths),
            str(cfg),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    result = json.loads(process.stdout.splitlines()[-1])
    assert result["status"] == status, result
    after, _ = read_json(pointer)
    if scenario == "approved":
        assert result["executed"] and result["receipt"] and after == expected
    else:
        assert not result["executed"] and not result["receipt"] and after == before
    assert agent.core.verify_run(run)[0]
    print(
        f"{scenario}: {status}; pointer_changed={before != after}; receipt={result['receipt']}"
    )


@pytest.mark.parametrize(
    "rows,failed_rule",
    [
        ([{"id": i, "feature": i} for i in range(3)], "row_count"),
        ([{"id": 0, "feature": i} for i in range(4)], "id_unique"),
        (
            [{"id": i, "feature": i if i != 2 else None} for i in range(4)],
            "feature_not_null",
        ),
        (
            [{"id": i, "feature": i if i != 2 else 11} for i in range(4)],
            "feature_range",
        ),
    ],
)
def test_gx_validation_cli_rules(tmp_path, rows, failed_rule):
    dataset, candidate, evidence = (
        tmp_path / x for x in ("dataset.json", "candidate.json", "validation.json")
    )
    write_json(dataset, {"rows": rows})
    _, dh = read_json(dataset)
    write_json(candidate, {"candidate_id": "candidate-a", "input_dataset_sha256": dh})
    process = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("reference.py")),
            "validate",
            str(dataset),
            str(candidate),
            str(evidence),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    observed = json.loads(process.stdout.splitlines()[-1])
    stored, _ = read_json(evidence)
    assert observed == stored
    assert {
        r["rule"] for r in observed["validation"]["checks"] if not r["success"]
    } == {failed_rule}
    assert observed["validation"]["passed"] is False
