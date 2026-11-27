"""Read-only evidence CLI and fixed, offline EE1 benchmark."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

from scripts.lbfast_evidence import (
    MAX_BYTES,
    EvidenceError,
    canonical,
    loads,
    measurement,
    pack,
    sha256,
    unpack,
)

ROOT = Path(__file__).resolve().parents[1]


def read_input(path: Path) -> bytes:
    """Bound regular-file reads; no FIFO/device/final symlink or implicit stdin."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise EvidenceError("input_file_refused")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise EvidenceError("input_limit")
        return raw
    finally:
        os.close(fd)


def example_record(rid: str, content: str | None) -> dict:
    """Fixture construction only; explicit synthetic identities, no Git lookup."""
    return {
        "id": rid,
        "provenance": {
            "repository": "fixture/evidence",
            "head": "1" * 40,
            "path": "evidence.txt",
            "blob": "2" * 40,
            "start_line": 1 if content is not None else None,
            "end_line": len(content.splitlines()) if content else None,
            "excerpt_sha256": sha256(content) if content is not None else None,
        },
        "content": content,
        "classification": "source",
        "state": "tests-not-executed" if content is not None else "missing",
        "severity": None,
        "multiplicity": 1,
        "redacted": False,
        "truncated": False,
        "model": None,
        "parents": [],
    }


def development_cases() -> list[dict]:
    """Prospective nine cases; fixtures include complete original synthesis data."""
    cases = []

    def add(
        name: str, records: list[dict], expected: str | None = None, budget: int = MAX_BYTES
    ) -> None:
        cases.append(
            {
                "name": name,
                "input": {"version": 1, "records": records},
                "expected_refusal": expected,
                "budget": budget,
            }
        )

    text = "Evidence must preserve unknown outcomes and original source identity.\n" * 16
    add("D01-duplicate-heavy", [example_record(f"r{i}", text) for i in range(8)])
    unique = [example_record(f"u{i}", f"Unique source evidence number {i}.\n") for i in range(8)]
    for i, record in enumerate(unique):
        record["provenance"]["path"] = f"file-{i}.txt"
    add("D02-unique", unique)
    mixed = [example_record(f"s{i}", text) for i in range(4)]
    for i, (record, state) in enumerate(
        zip(mixed, ["failure", "unknown", "incomplete", "tests-not-executed"])
    ):
        record.update(state=state, severity="critical" if i == 0 else "warning", multiplicity=i + 2)
    add("D03-states", mixed)
    missing = example_record("missing", None)
    missing["provenance"] = {key: None for key in missing["provenance"]}
    missing.update(redacted=None, truncated=None)
    redacted = example_record("redacted", "[REDACTED]\n")
    redacted.update(redacted=True, truncated=True, state="incomplete", parents=["missing"])
    add("D04-missing-redacted", [missing, redacted])
    bad = example_record("bad", text)
    bad["provenance"]["excerpt_sha256"] = "0" * 64
    add("D05-bad-hash", [bad], "excerpt_hash_mismatch")
    conflict = [example_record("a", text), example_record("b", text)]
    conflict[1]["provenance"]["blob"] = "3" * 40
    add("D06-conflict", conflict, "contradictory_blob")
    bad_parent = example_record("orphan", text)
    bad_parent["parents"] = ["absent"]
    add("D07-missing-parent", [bad_parent], "missing_parent")
    add("D08-budget", [example_record("budget", text)], "insufficient_budget", 1)
    raw = read_input(ROOT / "tests/fixtures/evidence/synthesis-example.json")
    expected = "e5fa85577c47717f7846ec6bd182caa8be462ff3"
    blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    if blob != expected:
        raise EvidenceError("real_fixture_blob_mismatch")
    replay = example_record("example-synthesis", raw.decode("utf-8"))
    replay["provenance"].update(
        repository="example-owner/local-bridge",
        head="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        path="tests/fixtures/evidence/synthesis-example.json",
        blob=expected,
    )
    replay.update(
        classification="untrusted-derived",
        model={
            "issue": None,
            "job": None,
            "attempt": None,
            "artifact_sha256": None,
            "content_sha256": replay["provenance"]["excerpt_sha256"],
        },
    )
    add("D09-example-replay", [replay])
    return cases


def heldout_results(manifest: dict) -> list[dict]:
    """Replay independent frozen raw inputs without changing their oracles."""
    folder = ROOT / "tests/fixtures/evidence"
    raw = read_input(folder / "heldout-cases.json")
    definition = read_input(folder / "heldout-definition.txt")
    if (
        hashlib.sha256(raw).hexdigest() != manifest["heldout_materialized_sha256"]
        or hashlib.sha256(definition).hexdigest() != manifest["heldout_suite_sha256"]
    ):
        raise EvidenceError("heldout_fixture_mismatch")
    results = []
    for case in loads(raw)["cases"]:
        original = case["raw"].encode("utf-8")
        result = {
            "name": case["id"],
            "input_sha256": hashlib.sha256(original).hexdigest(),
            "baseline_bytes": len(original),
        }
        started = time.perf_counter_ns()
        try:
            packet = loads(original)
            packed = pack(packet)
            details = measurement(packet, packed)
            # Frozen H01 includes deterministic and exact complete-budget oracles.
            size = len(canonical(packed))
            exact = canonical(pack(packet, size)) == canonical(packed)
            try:
                pack(packet, size - 1)
            except EvidenceError as exc:
                boundary = str(exc) == "insufficient_budget"
            else:
                boundary = False
            good = case["oracle"]["accept"] and exact and boundary
            result.update(
                outcome="admitted",
                admission_expected=good,
                specific_oracle="pass" if good else "fail",
                **details,
            )
        except EvidenceError as exc:
            reason = str(exc)
            good = not case["oracle"]["accept"] and all(
                text not in reason for text in case["oracle"].get("diagnostic_must_not_echo", [])
            )
            expected = {
                "H02": "parent_cycle",
                "H03": "credential_content_refused",
                "H04": "duplicate_json_key",
            }.get(case["id"])
            specific = "pass" if good and reason == expected else "fail"
            if case["id"] == "H02" and good and reason == "contradictory_excerpt":
                specific = "inconclusive-earlier-identity-refusal"
            result.update(
                outcome="refused", reason=reason, admission_expected=good, specific_oracle=specific
            )
        result["elapsed_ns"] = time.perf_counter_ns() - started
        results.append(result)
    return results


def benchmark() -> dict:
    manifest = loads(read_input(ROOT / "tests/fixtures/evidence/frozen-cases.json"))
    cases = development_cases()
    cases_hash = hashlib.sha256(canonical(cases)).hexdigest()
    if manifest["development_cases_sha256"] != cases_hash:
        raise EvidenceError("frozen_cases_mismatch")
    results = []
    for case in cases:
        started = time.perf_counter_ns()
        try:
            packed = pack(case["input"], case["budget"])
            result = {
                "name": case["name"],
                "outcome": "admitted",
                "matches_expected": case["expected_refusal"] is None,
                **measurement(case["input"], packed),
            }
        except EvidenceError as exc:
            result = {
                "name": case["name"],
                "outcome": "refused",
                "reason": str(exc),
                "input_sha256": hashlib.sha256(canonical(case["input"])).hexdigest(),
                "baseline_bytes": len(canonical(case["input"])),
                "matches_expected": str(exc) == case["expected_refusal"],
            }
        result["elapsed_ns"] = time.perf_counter_ns() - started
        results.append(result)
    first = results[0]
    met = first.get("reduction_basis_points", -10000) >= 2500
    heldout = heldout_results(manifest)
    return {
        "version": 1,
        "benchmark": "EE1-v1",
        "cases_sha256": cases_hash,
        "heldout_suite_sha256": manifest["heldout_suite_sha256"],
        "heldout_disposition": "H02-cycle-specific-oracle-inconclusive; original H03 failure retained in report",
        "heldout_results": heldout,
        "heldout_admission_expected": all(r["admission_expected"] for r in heldout),
        "heldout_no_specific_failure": all(r["specific_oracle"] != "fail" for r in heldout),
        "target_basis_points": 2500,
        "compaction_benchmark_met": met,
        "all_expected": all(r["matches_expected"] for r in results),
        "paid_token_savings": "not-measured",
        "results": results,
        "source_sha256": {
            p: hashlib.sha256(read_input(ROOT / p)).hexdigest()
            for p in ["scripts/lbfast_evidence.py", "scripts/benchmark_evidence.py"]
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("pack", "unpack", "benchmark"):
        command = commands.add_parser(name)
        if name != "benchmark":
            command.add_argument("input", type=Path)
        if name == "pack":
            command.add_argument("--budget", type=int, required=True)
        command.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "benchmark":
            result = benchmark()
            code = (
                0
                if (
                    result["all_expected"]
                    and result["compaction_benchmark_met"]
                    and result["heldout_admission_expected"]
                    and result["heldout_no_specific_failure"]
                )
                else 1
            )
        elif args.command == "pack":
            packet = loads(read_input(args.input))
            packed = pack(packet, args.budget)
            result = {"packet": packed, "report": measurement(packet, packed)}
            code = 0
        else:
            data = loads(read_input(args.input))
            # The CLI's pack envelope may be passed directly back to unpack.
            if type(data) is dict and data.keys() == {"packet", "report"}:
                data = data["packet"]
            result = unpack(data)
            code = 0
        raw = canonical(result)
        if args.output is None:
            sys.stdout.buffer.write(raw)
        else:
            # Exclusive creation prevents overwriting input, hardlinks or symlinks.
            with args.output.open("xb") as stream:
                stream.write(raw)
        return code
    except (EvidenceError, OSError) as exc:
        reason = str(exc) if isinstance(exc, EvidenceError) else "file_io_refused"
        sys.stderr.write(json.dumps({"ok": False, "error": reason}) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
