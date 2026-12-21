# Where this copy comes from

The canonical korg-ledger@v1 specification lives in
[korg](https://github.com/New1Direction/korg/tree/main/spec/korg-ledger-v1). Change it there.

`SPEC.md`, `conformance.json` and everything under `vectors/` listed in `SOURCE.json` are copied
from korg at commit `bb616756856b`, byte for byte. `tests/test_ledger_conformance.py` fails if one of
them is edited here.

To update: copy the files again from korg, then rewrite `SOURCE.json` with the new commit and
SHA-256 values.

## Files that exist only in korgex

| File | What it is |
| --- | --- |
| `conformance.korgex.json` | The two signed-journal vectors. korg's manifest does not list them. |
| `vectors/signed-intact.jsonl`, `vectors/signed-tampered.jsonl` | The signed journals themselves. |
| `conformance.py` | Runs korgex's own `src/ledger_spec.py` against both manifests. |
| `EVENTS.md` | korgex's event notes. Not part of the specification. |
| `_generate_vectors.py` | The old vector generator. It predates revision 1.1. Do not run it over the copied vectors. |

## Limits

- This copy does not include korg's JavaScript, Lean or web verifiers, its import fixtures or its tools.
- The redaction cases in `vectors/redaction/` are copied but korgex does not run them.
