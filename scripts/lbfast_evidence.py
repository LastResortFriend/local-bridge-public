"""Lossless, bounded evidence factoring. No network, model calls or execution."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import Any

from scripts.lbfast_base import redact_diagnostic

MAX_BYTES = 2 * 1024 * 1024
MAX_CONTENT = 256 * 1024
MAX_RECORDS = 256
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")
PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
STATES = {"success", "failure", "unknown", "incomplete", "missing", "tests-not-executed"}
FIELDS = {
    "id",
    "provenance",
    "content",
    "classification",
    "state",
    "severity",
    "multiplicity",
    "redacted",
    "truncated",
    "model",
    "parents",
}
PROVENANCE = {"repository", "head", "path", "blob", "start_line", "end_line", "excerpt_sha256"}
MODEL = {"issue", "job", "attempt", "artifact_sha256", "content_sha256"}


class EvidenceError(ValueError):
    """A fixed non-sensitive refusal code, never input text."""


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise EvidenceError(code)


def _shape(value: Any, keys: set[str]) -> None:
    _require(type(value) is dict and value.keys() == keys, "invalid_fields")


def _bounded(value: Any, depth: int = 0, count: list[int] | None = None) -> None:
    if count is None:
        count = [0, 0]
    count[0] += 1
    _require(depth <= 16 and count[0] <= 20000, "structure_limit")
    if type(value) is str:
        try:
            count[1] += len(value.encode("utf-8"))
        except UnicodeError:
            raise EvidenceError("invalid_utf8") from None
        _require(count[1] <= MAX_BYTES, "input_limit")
    elif type(value) is dict:
        for key, item in value.items():
            _require(type(key) is str, "invalid_json")
            _bounded(key, depth + 1, count)
            _bounded(item, depth + 1, count)
    elif type(value) is list:
        for item in value:
            _bounded(item, depth + 1, count)
    else:
        _require(value is None or type(value) in (int, bool), "invalid_json")
        if type(value) is int:
            _require(abs(value) <= 10**12, "integer_limit")


def canonical(value: Any) -> bytes:
    """Canonical UTF-8, sorted object keys, input array order, final newline."""
    _bounded(value)
    result = (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode("utf-8")
    _require(len(result) <= MAX_BYTES, "input_limit")
    return result


def loads(raw: bytes) -> Any:
    _require(type(raw) is bytes and len(raw) <= MAX_BYTES, "input_limit")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in items:
            _require(key not in result, "duplicate_json_key")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        if isinstance(exc, EvidenceError):
            raise
        raise EvidenceError("invalid_json") from None
    canonical(value)
    return value


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash(value: Any, length: int) -> None:
    _require(
        value is None
        or (type(value) is str and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None),
        "invalid_hash",
    )


def _integer(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _identifier(value: Any) -> bool:
    return type(value) is str and IDENTIFIER.fullmatch(value) is not None


def _safe_strings(value: Any) -> None:
    if type(value) is str:
        # Ignore only exact already-redacted assignment values in the detection
        # copy. The legacy redactor normalizes quotes/delimiters, so comparing
        # its output directly would falsely refuse safely redacted JSON.
        check = re.sub(
            r"(?i)(?:\b(?:access_token|api[_-]?key|password|client_secret|secret|token|"
            r"aws_secret_access_key)[\"']?\s*[:=]\s*|"
            r"--(?:access-token|api-key|password|client-secret|secret|token)(?:=|\s+))"
            r"(?:\"\[REDACTED\]\"|'\[REDACTED\]'|\[REDACTED\](?=$|[\s,;}&]))",
            "[REDACTED FIELD]",
            value,
        )
        _require(redact_diagnostic(check) == check, "credential_content_refused")
        # Recognizable AWS access-key forms are not covered by the legacy helper.
        # Refuse, never rewrite or include matching text in an error diagnostic.
        _require(
            re.search(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", value) is None, "credential_content_refused"
        )
        aws_filtered = re.sub(
            r"(?i)(\baws_secret_access_key[\"']?\s*[:=]\s*)"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s&,;]+)",
            r"\1[REDACTED]",
            check,
        )
        _require(aws_filtered == check, "credential_content_refused")
    elif type(value) is dict:
        for item in value.values():
            _safe_strings(item)
    elif type(value) is list:
        for item in value:
            _safe_strings(item)


def validate(packet: Any) -> None:
    """Validate retained evidence. External blob/artifact identities are assertions."""
    canonical(packet)
    _shape(packet, {"version", "records"})
    _require(type(packet["version"]) is int and packet["version"] == 1, "unsupported_version")
    records = packet["records"]
    _require(type(records) is list and 1 <= len(records) <= MAX_RECORDS, "record_limit")
    _safe_strings(packet)
    by_id = {}
    blobs = {}
    excerpts = {}
    models = {}
    for record in records:
        _shape(record, FIELDS)
        rid = record["id"]
        _require(_identifier(rid) and rid not in by_id, "invalid_record_id")
        by_id[rid] = record
        p = record["provenance"]
        _shape(p, PROVENANCE)
        repo = p["repository"]
        _require(
            repo is None or (type(repo) is str and REPOSITORY.fullmatch(repo) is not None),
            "invalid_repository",
        )
        path = p["path"]
        _require(
            path is None
            or (type(path) is str and len(path) <= 500 and PATH.fullmatch(path) is not None),
            "invalid_path",
        )
        _hash(p["head"], 40)
        _hash(p["blob"], 40)
        _hash(p["excerpt_sha256"], 64)
        start, end = p["start_line"], p["end_line"]
        for line in (start, end):
            _require(line is None or _integer(line, 1, 100000), "invalid_range")
        _require(start is None or end is None or start <= end, "invalid_range")
        content = record["content"]
        _require(content is None or type(content) is str, "invalid_content")
        if content is not None:
            _require(len(content.encode("utf-8")) <= MAX_CONTENT, "content_limit")
            _require(p["excerpt_sha256"] == sha256(content), "excerpt_hash_mismatch")
        else:
            _require(p["excerpt_sha256"] is None, "missing_content_hash")
        _require(type(record["state"]) is str and record["state"] in STATES, "invalid_state")
        _require(
            (content is not None and record["state"] != "missing")
            or (content is None and record["state"] in {"missing", "unknown", "incomplete"}),
            "contradictory_state",
        )
        _require(
            record["severity"] is None
            or (
                type(record["severity"]) is str
                and record["severity"] in {"info", "warning", "error", "critical"}
            ),
            "invalid_severity",
        )
        _require(_integer(record["multiplicity"], 1, 1000000), "invalid_multiplicity")
        for flag in (record["redacted"], record["truncated"]):
            _require(flag is None or type(flag) is bool, "invalid_flag")
        if (
            content is not None
            and start is not None
            and end is not None
            and record["redacted"] is False
            and record["truncated"] is False
        ):
            _require(len(content.splitlines()) == end - start + 1, "line_count_mismatch")
        kind = record["classification"]
        _require(
            type(kind) is str and kind in {"source", "untrusted-derived"}, "invalid_classification"
        )
        model = record["model"]
        if kind == "source":
            _require(model is None, "contradictory_model")
        else:
            _shape(model, MODEL)
            _require(model["issue"] is None or _integer(model["issue"], 1, 10**9), "invalid_issue")
            for key in ("job", "attempt"):
                _require(model[key] is None or _identifier(model[key]), "invalid_model_id")
            _hash(model["artifact_sha256"], 64)
            _hash(model["content_sha256"], 64)
            _require(model["content_sha256"] == p["excerpt_sha256"], "model_hash_mismatch")
            if model["job"] is not None and model["attempt"] is not None:
                key = (repo, model["job"], model["attempt"])
                if key in models:
                    _require(models[key] == model, "contradictory_model")
                models[key] = model
        parents = record["parents"]
        _require(
            type(parents) is list and len(parents) <= 32 and all(_identifier(x) for x in parents),
            "invalid_parents",
        )
        _require(len(set(parents)) == len(parents), "duplicate_parent")
        if all(p[k] is not None for k in ("repository", "head", "path", "blob")):
            key = (repo.lower(), p["head"], path)
            if key in blobs:
                _require(blobs[key] == p["blob"], "contradictory_blob")
            blobs[key] = p["blob"]
            if start is not None and end is not None:
                ekey = (*key, start, end, record["redacted"], record["truncated"], kind)
                if ekey in excerpts:
                    _require(excerpts[ekey] == p["excerpt_sha256"], "contradictory_excerpt")
                excerpts[ekey] = p["excerpt_sha256"]
    for record in records:
        _require(all(x in by_id for x in record["parents"]), "missing_parent")
    # Bounded iterative topological elimination; no recursive untrusted traversal.
    done = set()
    while len(done) < len(records):
        ready = {
            r["id"] for r in records if r["id"] not in done and all(p in done for p in r["parents"])
        }
        _require(bool(ready), "parent_cycle")
        done.update(ready)


def pack(packet: Any, budget: int = MAX_BYTES) -> dict[str, Any]:
    _require(_integer(budget, 1, MAX_BYTES), "invalid_budget")
    validate(packet)
    provenances, contents, records = [], [], []
    pmap, cmap = {}, {}
    for item in packet["records"]:
        record = dict(item)
        for field, table, index in (("provenance", provenances, pmap), ("content", contents, cmap)):
            value = record[field]
            key = canonical(value)
            if key not in index:
                index[key] = len(table)
                # Copy through canonical JSON so callers cannot mutate input via output.
                table.append(json.loads(key))
            record[field] = index[key]
        records.append(json.loads(canonical(record)))
    result = {
        "version": 1,
        "format": "lb-evidence-tables-v1",
        "provenances": provenances,
        "contents": contents,
        "records": records,
    }
    _require(len(canonical(result)) <= budget, "insufficient_budget")
    return result


def unpack(packed: Any) -> dict[str, Any]:
    canonical(packed)
    _shape(packed, {"version", "format", "provenances", "contents", "records"})
    _require(
        type(packed["version"]) is int
        and packed["version"] == 1
        and packed["format"] == "lb-evidence-tables-v1",
        "unsupported_version",
    )
    for name in ("provenances", "contents", "records"):
        _require(
            type(packed[name]) is list and 1 <= len(packed[name]) <= MAX_RECORDS, "table_limit"
        )
    records = []
    expanded_bytes = 0
    for item in packed["records"]:
        _shape(item, FIELDS)
        record = dict(item)
        for field, table_name in (("provenance", "provenances"), ("content", "contents")):
            index = record[field]
            table = packed[table_name]
            _require(_integer(index, 0, len(table) - 1), "invalid_reference")
            record[field] = table[index]
        expanded_bytes += len(canonical(record))
        _require(expanded_bytes <= MAX_BYTES, "expansion_limit")
        records.append(record)
    result = {"version": 1, "records": records}
    validate(result)
    # Also refuses aliases, unused entries and non-first-occurrence table orders.
    _require(canonical(pack(result)) == canonical(packed), "noncanonical_tables")
    return json.loads(canonical(result))


def measurement(packet: Any, packed: Any) -> dict[str, Any]:
    restored = unpack(packed)
    _require(canonical(restored) == canonical(packet), "roundtrip_mismatch")
    before, after = len(canonical(packet)), len(canonical(packed))
    return {
        "baseline_bytes": before,
        "packet_bytes": after,
        "required_sidecar_bytes": 0,
        "complete_packet_bytes": after,
        "saved_bytes": before - after,
        "reduction_basis_points": (before - after) * 10000 // before,
        "retained_records": len(packet["records"]),
        "retained_multiplicity": sum(r["multiplicity"] for r in packet["records"]),
        "states": dict(sorted(Counter(r["state"] for r in packet["records"]).items())),
        "input_sha256": hashlib.sha256(canonical(packet)).hexdigest(),
        "packet_sha256": hashlib.sha256(canonical(packed)).hexdigest(),
        "roundtrip_exact": True,
        "external_identities": "asserted-not-fetched",
        "paid_token_savings": "not-measured",
    }
