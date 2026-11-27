"""Isolated EE1 semantic/CLI regression tests; no host service or model work."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.benchmark_evidence import (
    ROOT,
    benchmark,
    development_cases,
    example_record,
    read_input,
)
from scripts.lbfast_evidence import (
    MAX_BYTES,
    EvidenceError,
    canonical,
    loads,
    measurement,
    pack,
    unpack,
)


class EvidenceTests(unittest.TestCase):
    def packet(self):
        return {"version": 1, "records": [example_record("one", "fact\n")]}

    def test_frozen_development_cases(self):
        result = benchmark()
        self.assertEqual(len(result["results"]), 9)
        self.assertTrue(result["all_expected"], result)
        self.assertTrue(result["compaction_benchmark_met"], result)
        self.assertTrue(result["heldout_admission_expected"], result)
        self.assertTrue(result["heldout_no_specific_failure"], result)
        self.assertEqual(len(result["heldout_results"]), 4)
        self.assertEqual(
            result["heldout_results"][1]["specific_oracle"], "inconclusive-earlier-identity-refusal"
        )
        self.assertGreater(
            result["results"][1]["complete_packet_bytes"], result["results"][1]["baseline_bytes"]
        )

    def test_roundtrip_and_determinism(self):
        for case in development_cases():
            if case["expected_refusal"] is not None:
                continue
            original = copy.deepcopy(case["input"])
            packed = pack(original)
            self.assertEqual(unpack(packed), original)
            self.assertEqual(canonical(packed), canonical(pack(original)))
            self.assertEqual(case["input"], original)
            measurement(original, packed)

    def test_report_complete_bytes_and_states(self):
        packet = development_cases()[2]["input"]
        packed = pack(packet)
        result = measurement(packet, packed)
        self.assertEqual(result["complete_packet_bytes"], len(canonical(packed)))
        self.assertEqual(result["required_sidecar_bytes"], 0)
        self.assertEqual(result["retained_multiplicity"], 14)
        self.assertEqual(
            set(result["states"]), {"failure", "unknown", "incomplete", "tests-not-executed"}
        )
        self.assertEqual(unpack(packed), packet)

    def test_null_redaction_and_model_preservation(self):
        packet = self.packet()
        record = packet["records"][0]
        record.update(
            classification="untrusted-derived",
            state="incomplete",
            redacted=True,
            truncated=True,
            severity="critical",
            multiplicity=7,
        )
        record["model"] = {
            "issue": 123,
            "job": "job-1",
            "attempt": None,
            "artifact_sha256": "a" * 64,
            "content_sha256": record["provenance"]["excerpt_sha256"],
        }
        self.assertEqual(unpack(pack(packet)), packet)

    def test_missing_hash_and_missing_values_do_not_imply_success(self):
        packet = self.packet()
        packet["records"][0]["provenance"]["excerpt_sha256"] = None
        with self.assertRaisesRegex(EvidenceError, "excerpt_hash_mismatch"):
            pack(packet)
        packet["records"][0] = example_record("missing", None)
        packet["records"][0]["state"] = "success"
        with self.assertRaisesRegex(EvidenceError, "contradictory_state"):
            pack(packet)

    def test_exact_budget_boundary(self):
        packet = self.packet()
        size = len(canonical(pack(packet)))
        self.assertEqual(len(canonical(pack(packet, size))), size)
        with self.assertRaisesRegex(EvidenceError, "insufficient_budget"):
            pack(packet, size - 1)
        for budget in (True, 0, -1, MAX_BYTES + 1):
            with self.assertRaisesRegex(EvidenceError, "invalid_budget"):
                pack(packet, budget)

    def test_cycle_and_duplicate_ids(self):
        packet = self.packet()
        packet["records"][0]["parents"] = ["one"]
        with self.assertRaisesRegex(EvidenceError, "parent_cycle"):
            pack(packet)
        packet = self.packet()
        packet["records"] *= 2
        with self.assertRaisesRegex(EvidenceError, "invalid_record_id"):
            pack(packet)

    def test_invalid_references_and_unused_tables(self):
        packed = pack(self.packet())
        for index in (-1, 1, True, "0", None):
            bad = copy.deepcopy(packed)
            bad["records"][0]["content"] = index
            with self.assertRaisesRegex(EvidenceError, "invalid_reference"):
                unpack(bad)
        packed["contents"].append("unused\n")
        with self.assertRaisesRegex(EvidenceError, "noncanonical_tables"):
            unpack(packed)

    def test_source_identity_not_silently_merged(self):
        packet = self.packet()
        other = copy.deepcopy(packet["records"][0])
        other["id"] = "other"
        other["provenance"]["head"] = "a" * 40
        packet["records"].append(other)
        packed = pack(packet)
        self.assertEqual(len(packed["provenances"]), 2)
        self.assertEqual(len(packed["contents"]), 1)
        self.assertEqual(unpack(packed), packet)

    def test_bad_types_fields_paths_hashes_ranges(self):
        for field, value in (
            ("severity", []),
            ("state", {}),
            ("multiplicity", True),
            ("redacted", 0),
            ("classification", []),
            ("parents", [None]),
        ):
            packet = self.packet()
            packet["records"][0][field] = value
            with self.assertRaises(EvidenceError):
                pack(packet)
        for field, value in (
            ("path", "../secret"),
            ("path", "a//b"),
            ("path", ".git/a"),
            ("path", "a/.hidden"),
            ("head", "A" * 40),
            ("start_line", True),
            ("end_line", 2),
        ):
            packet = self.packet()
            packet["records"][0]["provenance"][field] = value
            with self.assertRaises(EvidenceError):
                pack(packet)
        packet = self.packet()
        packet["records"][0]["unexpected"] = "not silently discarded"
        with self.assertRaisesRegex(EvidenceError, "invalid_fields"):
            pack(packet)

    def test_recognizable_credentials_refused_without_echo(self):
        secret = "ghp_" + "z" * 24
        packet = {"version": 1, "records": [example_record("secret", secret + "\n")]}
        with self.assertRaisesRegex(EvidenceError, "credential_content_refused") as caught:
            pack(packet)
        self.assertNotIn(secret, str(caught.exception))
        packet = {"version": 1, "records": [example_record("redacted", "[REDACTED]\n")]}
        packet["records"][0]["redacted"] = True
        self.assertEqual(unpack(pack(packet)), packet)

    def test_json_and_expansion_limits(self):
        for raw in (
            b'{"a":1,"a":2}',
            b'{"a":NaN}',
            b'{"a":1.5}',
            b'"\\ud800"',
            b"[" * 30 + b"0" + b"]" * 30,
            b" " * (MAX_BYTES + 1),
        ):
            with self.assertRaises(EvidenceError):
                loads(raw)
        packet = {"version": 1, "records": [example_record("one", "a" * 10000 + "\n")]}
        packed = pack(packet)
        packed["records"] = [dict(packed["records"][0], id=f"r{i}") for i in range(256)]
        with self.assertRaisesRegex(EvidenceError, "expansion_limit"):
            unpack(packed)

    def test_already_redacted_assignments_retained_but_flag_cannot_bypass_detection(self):
        for content in (
            '{"api_key":"[REDACTED]"}\n',
            '{"aws_secret_access_key":"[REDACTED]"}\n',
            "password='[REDACTED]'\n",
            "aws_secret_access_key=[REDACTED]\n",
        ):
            packet = {"version": 1, "records": [example_record("safe", content)]}
            packet["records"][0]["redacted"] = True
            self.assertEqual(unpack(pack(packet)), packet)
        for content in (
            'api_key="[REDACTED]suffix"\n',
            "api_key=[REDACTED]suffix\n",
            'aws_secret_access_key="not-redacted"\n',
            '{"api_key":"[REDACTED]"}\n' + "ASIA" + "Z" * 16 + "\n",
        ):
            packet = {"version": 1, "records": [example_record("unsafe", content)]}
            packet["records"][0]["redacted"] = True
            with self.assertRaisesRegex(EvidenceError, "credential_content_refused"):
                pack(packet)

    def test_cli_read_only_roundtrip_and_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.json"
            output = Path(directory) / "packed.json"
            source.write_bytes(canonical(self.packet()))
            command = [sys.executable, "-m", "scripts.benchmark_evidence"]
            result = subprocess.run(
                command + ["pack", str(source), "--budget", "2000", "--output", str(output)],
                cwd=ROOT,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, b"")
            restored = subprocess.run(
                command + ["unpack", str(output)],
                cwd=ROOT,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(json.loads(restored.stdout), self.packet())
            before = source.read_bytes()
            result = subprocess.run(
                command + ["pack", str(source), "--budget", "2000", "--output", str(source)],
                cwd=ROOT,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(source.read_bytes(), before)
            self.assertNotIn(str(source).encode(), result.stderr)
            link = Path(directory) / "link"
            link.symlink_to(source)
            with self.assertRaises(OSError):
                read_input(link)
            fifo = Path(directory) / "fifo"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(EvidenceError, "input_file_refused"):
                read_input(fifo)


if __name__ == "__main__":
    unittest.main()
