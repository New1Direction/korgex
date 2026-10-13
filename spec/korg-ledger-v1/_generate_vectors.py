#!/usr/bin/env python3
"""
Regenerate the korg-ledger@v1 conformance vectors from the reference impl.

Run from the repo root:  python3 spec/korg-ledger-v1/_generate_vectors.py

Produces vectors/*.jsonl + conformance.json. The frozen tip_entry_hash values
are the cross-language oracle: any conforming implementation (the Rust core in
idea #2, a JS verifier, etc.) MUST reproduce them byte-for-byte. Vectors are
fully deterministic — no timestamps, no randomness — so regeneration is stable.
"""
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
from src import ledger_spec as S  # noqa: E402

HERE = os.path.dirname(__file__)
VEC = os.path.join(HERE, "vectors")
HMAC_KEY = "korg-conformance-key"

# Canonical Korg's signed fixture, vendored byte-for-byte and NEVER regenerated:
# crates/korg-verify/tests/fixtures/signed-events.jsonl in github.com/New1Direction/korg
# (signed by korg's Python writer, Ed25519 seed [42; 32]). Each event carries an
# `event_sig` over its preimage, so it only verifies if `event_sig` is excluded from
# the preimage (SPEC §3). SIGNED_PUBKEY is the matching raw public key (hex).
SIGNED_INTACT = "signed-intact.jsonl"
SIGNED_PUBKEY = "197f6b23e16c8532c6abc838facd5ea789be0c76b2920334039bfa8b3d368d61"

# Deterministic base events — representative of a real korgex run, no clocks/RNG.
BASE = [
    {"schema_version": "1.0", "seq_id": 1, "source_agent": "agent:conformance",
     "tool_name": "user_prompt", "args": {"prompt": "add a function"},
     "result": {}, "success": True, "duration_ms": 0},
    {"schema_version": "1.0", "seq_id": 2, "source_agent": "agent:conformance",
     "tool_name": "llm_inference", "args": {"model": "m", "prompt_tokens": 10},
     "result": {"completion_tokens": 4}, "success": True, "duration_ms": 12, "triggered_by": 1},
    {"schema_version": "1.0", "seq_id": 3, "source_agent": "agent:conformance",
     "tool_name": "Write", "args": {"path": "mathx.py"},
     "result": {"ok": True}, "success": True, "duration_ms": 3, "triggered_by": 2},
]

# Non-BMP / surrogate-pair vector — the code path the ASCII-only BASE never
# exercises. canonicalize() escapes non-ASCII as \uXXXX, so a U+10000+ codepoint
# becomes a UTF-16 SURROGATE PAIR (e.g. U+1F600 → 😀). That is the most
# likely place a hand-written Rust/JS canonicalizer silently diverges from
# Python's json.dumps (emitting \u{1F600}, the raw 4-byte UTF-8, or upper-case
# hex would all break byte-for-byte equality). Pinning a frozen tip over these
# bytes makes the surrogate-pair contract part of the conformance oracle.
#   U+1F600  GRINNING FACE (emoji, astral plane → surrogate pair)
#   U+4E2D   中 (CJK, BMP → single 中)
#   U+10000  LINEAR B SYLLABLE B008 A (first astral codepoint → 𐀀)
#   U+1F4A9  PILE OF POO (astral, in a result field too)
BASE_NONBMP = [
    {"schema_version": "1.0", "seq_id": 1, "source_agent": "agent:conformance",
     "tool_name": "user_prompt",
     "args": {"prompt": "make it \U0001F600 in 中文 \U00010000"},
     "result": {}, "success": True, "duration_ms": 0},
    {"schema_version": "1.0", "seq_id": 2, "source_agent": "agent:conformance",
     "tool_name": "llm_inference", "args": {"model": "m中", "prompt_tokens": 7},
     "result": {"completion_tokens": 3, "note": "ok \U0001F4A9"},
     "success": True, "duration_ms": 9, "triggered_by": 1},
    {"schema_version": "1.0", "seq_id": 3, "source_agent": "agent:conformance",
     "tool_name": "Write",
     "args": {"path": "中文.py", "snippet": "# \U0001F600 \U00010000"},
     "result": {"ok": True}, "success": True, "duration_ms": 4, "triggered_by": 2},
]


def chain(events, key=None):
    """Stamp prev_hash/entry_hash onto a fresh copy of the events."""
    out, prev = [], S.GENESIS_HASH
    for e in events:
        e = dict(e, prev_hash=prev)
        e["entry_hash"] = S.chain_hash(e, key=key)
        prev = e["entry_hash"]
        out.append(e)
    return out


def read_jsonl(name):
    with open(os.path.join(VEC, name)) as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(name, events):
    with open(os.path.join(VEC, name), "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def main():
    os.makedirs(VEC, exist_ok=True)
    key = HMAC_KEY.encode()

    basic = chain(BASE)
    hmacv = chain(BASE, key=key)
    nonbmp = chain(BASE_NONBMP)

    # tampered: edit event 2's content, keep its (now-stale) entry_hash
    tcontent = [dict(e) for e in basic]
    tcontent[1] = dict(tcontent[1], args={"model": "EVIL", "prompt_tokens": 10})

    # tampered: delete the middle event (breaks event 3's prev_hash link)
    tdelete = [dict(basic[0]), dict(basic[2])]

    # tampered signed: edit event 2's tool args, keeping its (now-stale) entry_hash
    # AND event_sig — a signed journal must still localize real tampering.
    signed = read_jsonl(SIGNED_INTACT)
    tsigned = [dict(e) for e in signed]
    tsigned[1] = dict(tsigned[1], event=dict(tsigned[1]["event"], args={"file": "evil.py"}))

    write_jsonl("basic-intact.jsonl", basic)
    write_jsonl("hmac-intact.jsonl", hmacv)
    write_jsonl("nonbmp-intact.jsonl", nonbmp)
    write_jsonl("tampered-content.jsonl", tcontent)
    write_jsonl("tampered-deletion.jsonl", tdelete)
    write_jsonl("signed-tampered.jsonl", tsigned)

    manifest = {
        "spec_version": S.SPEC_VERSION,
        "canonicalization": "JSON, keys sorted by code point, separators (',',':'), "
                            "non-ASCII \\uXXXX-escaped; integers within +/-(2^53-1); "
                            "preimage = event minus entry_hash and event_sig",
        "hmac": "HMAC-SHA256 over the same preimage when a key is present",
        "vectors": [
            {"file": "basic-intact.jsonl", "key": None, "verify": "intact",
             "tip_entry_hash": basic[-1]["entry_hash"]},
            {"file": "hmac-intact.jsonl", "key": HMAC_KEY, "verify": "intact",
             "tip_entry_hash": hmacv[-1]["entry_hash"]},
            {"file": "nonbmp-intact.jsonl", "key": None, "verify": "intact",
             "tip_entry_hash": nonbmp[-1]["entry_hash"]},
            {"file": "tampered-content.jsonl", "key": None, "verify": "tampered",
             "error_contains": "seq 2"},
            {"file": "tampered-deletion.jsonl", "key": None, "verify": "tampered",
             "error_contains": "seq 3"},
            {"file": SIGNED_INTACT, "key": None, "verify": "intact",
             "tip_entry_hash": signed[-1]["entry_hash"],
             "event_sig_pubkey": SIGNED_PUBKEY},
            {"file": "signed-tampered.jsonl", "key": None, "verify": "tampered",
             "error_contains": "seq 2"},
        ],
    }
    with open(os.path.join(HERE, "conformance.json"), "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    print("wrote vectors + conformance.json")
    print("  basic  tip:", basic[-1]["entry_hash"])
    print("  hmac   tip:", hmacv[-1]["entry_hash"])
    print("  nonbmp tip:", nonbmp[-1]["entry_hash"])
    print("  signed tip:", signed[-1]["entry_hash"], "(frozen, from canonical Korg)")


if __name__ == "__main__":
    main()
