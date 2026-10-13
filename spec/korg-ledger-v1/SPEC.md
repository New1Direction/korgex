# korg-ledger@v1 — Tamper-Evident Cognition Ledger

**Status:** FROZEN · **Version:** `korg-ledger@v1` · **Reference:** [`src/ledger_spec.py`](../../src/ledger_spec.py) · **Conformance:** [`conformance.json`](./conformance.json) · **Event shapes:** [`EVENTS.md`](./EVENTS.md)

This document is the normative definition of korg's tamper-evident event ledger.
It is intentionally small and language-agnostic. Any implementation — the Rust
core (`korg-registry`), the Python reference (korgex), a JS verifier — is
**conformant** iff it reproduces the frozen [conformance vectors](./vectors/)
byte-for-byte. The reference module and this document MUST agree; the vectors
are the tie-breaker.

> The guarantee in one line: a journal is a hash-chain of events; any edit,
> deletion, insertion, or reorder is detectable and localized to a `seq_id`.
> With an HMAC key it is tamper-**proof** (unforgeable without the key), not
> merely tamper-**evident**.

## 1. Event

An event is a JSON object. The chain is defined over two reserved fields; all
other fields are opaque application payload (korgex uses `seq_id`, `tool_name`,
`args`, `result`, `success`, `duration_ms`, `triggered_by`, `source_agent`,
`schema_version`, …). The cross-subsystem meaning of those payload fields — the
shared event vocabulary korgex, korgchat, and thumper all emit so one journal
can hold their events interleaved — is specified in [`EVENTS.md`](./EVENTS.md).

| Field | Type | Meaning |
|---|---|---|
| `prev_hash` | hex string (64) | the previous event's `entry_hash`, or the genesis anchor for the first event |
| `entry_hash` | hex string (64) | this event's hash (see §3) |
| `event_sig` | hex string (128), optional | canonical Korg's per-event Ed25519 signature over the preimage (see §8); excluded from the preimage |

`GENESIS_HASH` = `"0" * 64` (64 zero characters).

## 2. Canonicalization

To hash an event, first canonicalize a JSON value to bytes. The rules (these are
what make the hash reproducible across languages):

1. Serialize as JSON.
2. **Object keys sorted** ascending by Unicode code point.
3. **No insignificant whitespace** — item separator `,`, key/value separator `:`.
4. **Non-ASCII escaped** as `\uXXXX`; output is pure ASCII (so there is no UTF-8
   encoding ambiguity). Encode the resulting ASCII string to bytes.

5. **Number domain** — integers MUST be within ±(2^53−1); NaN/±Infinity are
   rejected (see §7).

Reference: `json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")`
after the range check. Equivalent to RFC 8785 (JCS) for the JSON subset korg emits
(objects, arrays, strings, integers, booleans, null — no floats).

```
canonicalize({"z": [3, 2], "a": {"y": 1, "x": 2}})  ==  b'{"a":{"x":2,"y":1},"z":[3,2]}'
```

Non-ASCII is escaped to its `\uXXXX` form so the output is pure ASCII — e.g. a
value of `"é"` serializes to the six-character escape `"é"`, never raw UTF-8.
(See the conformance test `test_canonicalize_is_sorted_compact_ascii` for the
exact byte-level assertion.)

Codepoints above the BMP (≥ U+10000) escape as a **lower-case UTF-16 surrogate
pair**, not a single `\u{...}`: e.g. U+1F600 → `😀`. This is the most
common place a hand-written canonicalizer diverges, so it has its own frozen
vector — `nonbmp-intact.jsonl` (emoji U+1F600, CJK U+4E2D, astral U+10000) — and
the pinned check `test_surrogate_pair_canonicalization_is_pinned`. Reproduce that
tip or you are not conformant.

## 3. `entry_hash`

The **preimage** is the canonicalization of the event with its `HASH_FIELDS`
removed — `HASH_FIELDS = ["entry_hash", "event_sig"]` in every implementation.
`prev_hash` IS included; that is what links the chain. `event_sig` is excluded
because it is a signature *over* the preimage (§8); an implementation that hashes
it reports every signed canonical-Korg journal as tampered.

```
preimage = canonicalize({ k: v for k, v in event if k not in HASH_FIELDS })
entry_hash = sha256(preimage).hexdigest()                 # tamper-EVIDENT
entry_hash = hmac_sha256(key, preimage).hexdigest()       # tamper-PROOF (key present)
```

Hex is lowercase.

## 4. Chaining

For events in journal order `e₁, e₂, … eₙ`:

- `e₁.prev_hash == GENESIS_HASH`
- `eᵢ.prev_hash == eᵢ₋₁.entry_hash`  for `i > 1`
- each `eᵢ.entry_hash == chain_hash(eᵢ)` per §3

## 5. Verification

`verify_chain(events, key=None) -> errors[]` ( `[]` ⇔ intact ). Walk events in
order, tracking `expected_prev` (starts at `GENESIS_HASH`):

- if `entry_hash` is absent → error "not chained";
- if `prev_hash != expected_prev` → error "broken link" (insert/delete/reorder);
- if the event is outside the number domain (§7) → error "not canonicalizable"
  (the event is unverifiable — report it, never crash and never call it tampered);
- if `chain_hash(event, key) != entry_hash` → error "content tampered";
- set `expected_prev = entry_hash`.

Each error names the offending `seq_id`. A verifier given the wrong key (or no
key for a keyed chain) MUST report tampering.

`verify_dag(events) -> errors[]` additionally checks the causal structure:
`seq_id`s are unique, and every `triggered_by` references an existing,
**strictly earlier** `seq_id`. The strictly-earlier rule makes rewind-by-
truncation sound (cutting at seq N never orphans a survivor).

## 6. Conformance

[`conformance.json`](./conformance.json) lists vectors in [`vectors/`](./vectors/):

- **intact** vectors MUST `verify_chain == []` **and** the last event's
  `entry_hash` MUST equal the frozen `tip_entry_hash`. This is the cross-impl
  oracle — reproduce the tip or you are not conformant.
- **tampered** vectors MUST produce a non-empty error containing the named
  `seq`.
- the HMAC vector uses key `"korg-conformance-key"`; verifying it with no key
  MUST fail.
- `signed-intact.jsonl` is canonical Korg's signed fixture, vendored byte-for-byte
  (see §8) and never regenerated; its `event_sig_pubkey` verifies every
  `event_sig` over the §3 preimage. `signed-tampered.jsonl` edits event 2 and
  keeps its stale `entry_hash` + `event_sig`.

Run the reference harness: `python3 spec/korg-ledger-v1/conformance.py`
(exit 0 = conformant). Regenerate vectors: `python3 spec/korg-ledger-v1/_generate_vectors.py`.

## 7. v1 scope / non-goals

- v1 defines integrity (chain) and causal well-formedness (DAG). It does **not**
  define event semantics, signatures over the chain *tip* (an Ed25519 signature
  over the final `entry_hash` is a v1.1 candidate), or transport.
- **Number domain** (matches canonical Korg). Canonicalizable integers are within
  ±(2^53−1), the range a JS `Number` represents exactly. Every verifier rejects
  integers beyond it and NaN/±Infinity (not valid JSON) as "not canonicalizable".
  Finite floats are out of scope: Python hashes them, but the in-browser verifier
  (`src/assets/korg_verify.js`) reports such an event unverifiable because JS and
  Python format floats differently (`1e-05` vs `0.00001`). korgex's writers store
  out-of-domain integers and NaN/Infinity as their exact string form
  (`ledger_spec.to_number_domain`) so recording a tool call never fails.

## 8. Compatibility with canonical Korg

korgex is a reference client of [canonical Korg](https://github.com/New1Direction/korg)
(`spec/korg-ledger-v1/SPEC.md` §8 there). Journals written by either verify in the
other, in Python and in the browser:

- **`event_sig`**: optional lowercase-hex Ed25519 signature (64 bytes) over the
  raw §3 preimage bytes. It is excluded from the preimage, so signed and unsigned
  journals chain identically and every pre-existing vector is unchanged. korgex
  does not write `event_sig` and its chain verifiers do not check it: the
  signature is attributability, not integrity. Because it sits outside the hash,
  stripping or altering it does not break the chain. To rely on it, verify it
  against a pinned public key (`preimage()` in `src/ledger_spec.py` returns the
  signed bytes).
- **Number domain**: as §7.
- **Key order**: by Unicode code point in every implementation (the browser
  verifier does not use UTF-16 code-unit `Array.sort()`).
- **Oracle**: `signed-intact.jsonl` (Korg's `crates/korg-verify/tests/fixtures/signed-events.jsonl`,
  signed with seed `[42; 32]`) is verified by `tests/test_ledger_conformance.py`
  (chain + signatures) and `tests/test_audit_report.py` (browser verifier).
