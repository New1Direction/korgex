"""
ledger_spec.py — the korg-ledger@v1 reference implementation.

This is the FROZEN definition of korg's tamper-evident cognition ledger, lifted
out of korgex so it is owned by the spec, not by one app. It is deliberately
dependency-free (stdlib only: json, hashlib, hmac) so it can be vendored
anywhere and so the canonicalization is unambiguous enough to re-implement in
Rust/JS against the same conformance vectors (see spec/korg-ledger-v1/).

The guarantee: a sequence of events is hash-chained — each event carries
`prev_hash` (the previous event's `entry_hash`, or GENESIS for the first) and
`entry_hash` (the hash of its own canonical preimage). Any edit, deletion,
insertion, or reorder breaks the chain and is localized to a seq_id. With an
HMAC key the chain is tamper-PROOF (unforgeable without the key), not merely
tamper-evident.

The written specification lives at spec/korg-ledger-v1/SPEC.md; this module and
that document MUST agree, and both are pinned by spec/korg-ledger-v1/conformance.json.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math

SPEC_VERSION = "korg-ledger@v1"

# The chain anchor: prev_hash of the first event in a journal.
GENESIS_HASH = "0" * 64

# Fields that ARE the hash/signature and so are excluded from the preimage.
# `event_sig` is canonical Korg's per-event Ed25519 signature (SPEC §8.1): it signs
# the preimage, so it cannot be part of it. Must match the Rust core and the JS
# verifier (assets/korg_verify.js) exactly, or signed journals read as tampered.
HASH_FIELDS = ("entry_hash", "event_sig")

# Largest integer every verifier can represent exactly (a JS Number is an
# IEEE-754 double). Beyond this, the JS verifier would hash a rounded value.
SAFE_INT_MAX = 2**53 - 1


def _reject_out_of_domain(value) -> None:
    """Raise ValueError on integers beyond ±(2^53-1) (SPEC §7, number domain).
    NaN/Infinity are rejected by ``allow_nan=False`` in canonicalize. Finite
    floats are out of v1 scope but are left alone, matching canonical Korg."""
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > SAFE_INT_MAX:
            raise ValueError(f"integer out of safe range (|n| > 2^53-1): {value}")
    elif isinstance(value, dict):
        for v in value.values():
            _reject_out_of_domain(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _reject_out_of_domain(v)


def to_number_domain(value):
    """Producer-side guard: return a copy of ``value`` with numbers the verifiers
    cannot agree on (integers beyond ±(2^53-1), NaN, ±Infinity) replaced by
    their exact string form, so recording a tool call never fails canonicalize.
    Everything else (including finite floats) is returned unchanged."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(value) if abs(value) > SAFE_INT_MAX else value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {k: to_number_domain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_number_domain(v) for v in value]
    return value


def canonicalize(value) -> bytes:
    """Canonical byte encoding of a value for hashing (korg-ledger@v1).

    Rules (must hold cross-language):
      - JSON serialization with object keys sorted lexicographically by code point;
      - no insignificant whitespace (item separator ",", key separator ":");
      - non-ASCII escaped as \\uXXXX (ASCII-only output) → no UTF-8 ambiguity;
      - integers beyond ±(2^53-1) and NaN/Infinity raise ValueError.
    Two implementations hashing the same logical event MUST produce identical bytes.
    """
    _reject_out_of_domain(value)
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")


def preimage(event: dict) -> bytes:
    """The canonical bytes an event's `entry_hash` (and `event_sig`) cover: the
    event minus HASH_FIELDS, canonicalized. Raises ValueError when out of domain."""
    return canonicalize({k: v for k, v in event.items() if k not in HASH_FIELDS})


def chain_hash(event: dict, key: bytes | None = None) -> str:
    """Compute an event's `entry_hash`.

    Preimage = canonical encoding of the event with its hash/signature fields
    (HASH_FIELDS) removed. `prev_hash` IS part of the preimage — that is what
    links each entry to the one before it. With `key`, the digest is
    HMAC-SHA256; otherwise SHA-256. Returns lowercase hex.
    """
    data = preimage(event)
    if key is not None:
        return hmac.new(key, data, hashlib.sha256).hexdigest()
    return hashlib.sha256(data).hexdigest()


def verify_chain(events: list, key: bytes | None = None,
                 expected_tip: str | None = None) -> list:
    """Recompute the hash-chain and report tampering. Returns [] iff intact.

    Each error is localized to a seq_id:
      - content edit         → `entry_hash` ≠ recomputed hash;
      - delete/insert/reorder → an event's `prev_hash` ≠ the prior event's
        `entry_hash` (broken link).
    With `key`, recomputation uses HMAC, so a tail rewritten without the key
    fails even though it is internally self-consistent.

    With `expected_tip` (a genuine tip hash anchored externally — a public
    timestamp, a signed post, a git tag), the chain's actual tip is compared to
    it. This is what closes the unkeyed-regeneration hole: a forger can edit a
    body and re-link + re-hash the whole downstream chain so the per-event checks
    above all pass, but the resulting tip cannot match a tip published before the
    forgery. Without an anchor (or a key), a fully regenerated chain is undetectable.
    """
    errors = []
    expected_prev = GENESIS_HASH
    for e in events:
        sid = e.get("seq_id")
        stored = e.get("entry_hash")
        if stored is None:
            errors.append(f"seq {sid}: missing entry_hash (event is not chained)")
            expected_prev = None
            continue
        if e.get("prev_hash") != expected_prev:
            errors.append(
                f"seq {sid}: prev_hash breaks the chain "
                f"(an event was inserted, deleted, or reordered)")
        try:
            computed = chain_hash(e, key=key)
        except ValueError as ex:
            # Out-of-domain number: verifiers in other languages could not agree
            # on these bytes, so report the event unverifiable — never crash.
            errors.append(f"seq {sid}: not canonicalizable ({ex})")
            expected_prev = stored
            continue
        if computed != stored:
            errors.append(f"seq {sid}: entry_hash mismatch (content was tampered)")
        expected_prev = stored
    if expected_tip is not None:
        actual_tip = events[-1].get("entry_hash") if events else None
        if actual_tip != expected_tip:
            errors.append(
                "tip does not match the anchored tip "
                "(chain may have been wholly regenerated/forged)")
    return errors


def json_int(value):
    """The integer a JSON value denotes, or None (korg-ledger@v1 §9.2).

    A ledger integer is a JSON number with an integral value within ±(2^53-1).
    Booleans are NOT integers (Python's ``bool`` subclasses ``int``; Rust and JS
    treat ``true`` as a boolean), and an integral float such as ``2.0`` IS the
    integer 2 (JS cannot tell ``2.0`` from ``2`` after parsing, so every verifier
    must accept it to agree)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if abs(value) <= SAFE_INT_MAX else None
    if isinstance(value, float) and value.is_integer() and abs(value) <= SAFE_INT_MAX:
        return int(value)
    return None


def _seq_label(e: dict) -> str:
    sid = json_int(e.get("seq_id"))
    return "?" if sid is None else str(sid)


def causal_parent(event: dict):
    """Resolve an event's causal parent across the flat and nested shapes (§9.3).

    Returns ``(parent, error)``: ``parent`` is the parent seq_id (int) or None
    for a root; ``error`` is a message (without the ``seq N:`` prefix) when the
    link is malformed. A flat record carries ``triggered_by`` at the top level, a
    nested JournalEvent under ``metadata``; ``null`` and absence both mean root.
    When both are present they must name the same parent."""
    raw = []
    if event.get("triggered_by") is not None:
        raw.append(event["triggered_by"])
    md = event.get("metadata")
    if isinstance(md, dict) and md.get("triggered_by") is not None:
        raw.append(md["triggered_by"])
    if not raw:
        return None, None
    parsed = []
    for v in raw:
        n = json_int(v)
        if n is None:
            return None, "triggered_by is not an integer"
        parsed.append(n)
    if len(parsed) == 2 and parsed[0] != parsed[1]:
        return None, f"conflicting triggered_by (top-level {parsed[0]} vs metadata {parsed[1]})"
    return parsed[0], None


def verify_dag(events: list) -> list:
    """Check the causal DAG (korg-ledger@v1 §5 + §9, revision 1.1).

    Returns a list of error strings ([] == valid). Invariants:
      - seq_ids are unique integers;
      - every causal parent — top-level ``triggered_by`` (flat) or
        ``metadata.triggered_by`` (nested JournalEvent) — is a well-formed integer
        that references an existing seq_id that is STRICTLY EARLIER.
    The strictly-earlier rule is what makes rewind-by-truncation sound: cutting
    at seq N can never orphan a survivor, because a survivor's parent (< its own
    seq ≤ N) also survives.

    Ported from korg's reference adapter (``adapters/korg-ledger-py``). The error
    strings are pinned by the conformance manifest and must match korg's Rust,
    JavaScript and Python verifiers byte for byte.
    """
    errors: list[str] = []
    if not isinstance(events, list):
        return ["events is not a list"]
    dicts = [e for e in events if isinstance(e, dict)]
    seqs = [n for n in (json_int(e.get("seq_id")) for e in dicts) if n is not None]
    seqset = set(seqs)
    if len(seqset) != len(seqs):
        errors.append("duplicate seq_id present")
    for e in dicts:
        label = _seq_label(e)
        tb, err = causal_parent(e)
        if err is not None:
            errors.append(f"seq {label}: {err}")
            continue
        if tb is None:
            continue
        sid = json_int(e.get("seq_id"))
        if tb not in seqset:
            errors.append(f"seq {label}: triggered_by {tb} does not exist")
        elif sid is None:
            errors.append(f"seq ?: triggered_by {tb} cannot be ordered (seq_id is not an integer)")
        elif tb >= sid:
            errors.append(f"seq {label}: triggered_by {tb} is not strictly earlier")
    return errors


def rewind_events(events: list, target_seq: int) -> list:
    """Truncate events to seq_id <= target_seq. Pure; preserves order.

    Sound for branched DAGs precisely because edges point strictly backward
    (see verify_dag) — no survivor is ever left dangling.
    """
    return [e for e in events if (e.get("seq_id") is None or e["seq_id"] <= target_seq)]
