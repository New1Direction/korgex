"""
korg_ledger.py — korgex ledger client (schema v1.0)

Posts AgentToolCall events to a running korg web server at POST /api/agent/tool-call.
Returns the assigned seq_id so callers can wire triggered_by on subsequent events.

Design rules (see agent_event_spec.md in the korg repo):

  §1  One event per completed tool call. Call record_tool_call() after the tool returns.
      If the agent crashes before a call completes, no event is written. Correct behavior.

  §2  triggered_by: seq_id of the event that caused this call (None for root events).
      Internal tool composition is not ledgered — only calls at the agent decision boundary.
      Parallel tool calls from the same LLM batch share triggered_by (they are siblings).
      Retry's triggered_by points at the failure event, not the original call.

  §2a llm_inference parent rule. Round-N's llm_inference.triggered_by points at
      round-(N-1)'s llm_inference seq_id — NOT at the most recent tool call from
      round-(N-1). The cause of round-N's inference is the prior inference's
      decision to keep going, not any specific tool result.

      Naive "chain to the most recent emitted event" implementations look right
      on inspection and pass topological checks, but break rewind semantics:
      replaying from a tool_call seq backward skips the llm_inference that
      actually produced the next round's prompt.

      WRONG (naive chaining):
        seq=1 user_prompt   triggered_by=None
        seq=2 llm_inference triggered_by=1
        seq=3 Edit          triggered_by=2
        seq=4 llm_inference triggered_by=3   ← wrong: round 2's LLM was not
                                                caused by the Edit, it was
                                                caused by round 1's LLM
                                                deciding to take another turn

      CORRECT:
        seq=4 llm_inference triggered_by=2   ← round-(N-1)'s llm_inference

      Tool calls within a round are still siblings under that round's
      llm_inference (rule §2): seq=3 Edit's triggered_by remains 2.

  §3  1 KB threshold applied uniformly. Hashing convention:
        - JSON field values: compact JSON → UTF-8 bytes → SHA-256
        - String values: UTF-8 bytes → SHA-256
        - Binary values: raw bytes → SHA-256
      Two agents emitting the same content MUST produce the same SHA-256.
      Blobs are written before events (blob-first atomicity).
      Missing blobs on replay are a ledger integrity failure — abort loudly.

  §4  Originator is determined by walking triggered_by back to the root user_prompt.
      There is no separate originator field. The causal chain is the audit answer.

  §5  Client serializes ledger writes (spec §7.5). The background thread issues exactly
      one HTTP request at a time. The agent loop enqueues non-blocking; if the queue
      fills (maxsize=256), the oldest item is dropped with a WARNING. Never blocks the
      agent loop. Never grows unboundedly.

Actor identity convention:
  agent:<name>@<version>   — agent runtimes (e.g. "agent:korgex@0.2.2")
  human:<identifier>       — human overrides (e.g. "human:dusk")
  korg:<component>         — internal korg events (written by korg itself)
  mcp:<server-name>        — MCP server clients
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
from pathlib import Path
from typing import Any

import requests

from src.sanitize import redact

logger = logging.getLogger(__name__)

# korg_dogfood.py validates events carry this; missing == rejected (spec §1.0).
SCHEMA_VERSION = "1.0"

# Any field value serialising to more than this many bytes is content-addressed.
# Applied uniformly — no exceptions for "small" payloads. (spec §3)
CONTENT_REF_THRESHOLD_BYTES = 1024

# Background writer queue capacity (spec §7.5).
# If korg is unreachable and 256 events pile up, oldest is dropped with a warning.
_QUEUE_MAXSIZE = 256

# Blob store location (v1). Must match the path korg expects.
# Override via KORG_BLOB_DIR env var.
_DEFAULT_BLOB_DIR = Path(".korg") / "blobs"


def _blob_dir() -> Path:
    """Where content-addressed payloads live. KORG_BLOB_DIR wins; else blobs sit
    NEXT TO the journal (KORG_JOURNAL_PATH parent) so a run with an out-of-repo
    journal doesn't leak blobs into a cwd-relative .korg (the no_escape leak the
    self-coding bench caught live); else the default .korg/blobs."""
    if os.environ.get("KORG_BLOB_DIR"):
        return Path(os.environ["KORG_BLOB_DIR"])
    journal = os.environ.get("KORG_JOURNAL_PATH")
    if journal:
        return Path(journal).parent / "blobs"
    return _DEFAULT_BLOB_DIR


def _korg_url() -> str:
    return os.environ.get("KORG_URL", "http://localhost:8080")


def _agent_identity() -> str:
    """Return the canonical actor identity string for this korgex runtime."""
    try:
        from importlib.metadata import version
        ver = version("korgex")
    except Exception:
        ver = "dev"
    return f"agent:korgex@{ver}"


def _llm_call_args(
    model: str,
    prompt_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    uncached_input_tokens: int | None = None,
) -> dict:
    """Shape the ``args`` of an ``llm_inference`` event — one place so every transport
    (HTTP / bridge / local journal) records the same thing.

    The disjoint prompt-cache breakdown is folded in ONLY when caching is active
    (a read or a write happened). On a cold turn nothing extra is added, so the
    on-disk shape is byte-identical to pre-cache journals — older readers and the
    hash-chain over historical events are undisturbed. ``uncached_input_tokens`` is
    the full-rate input (no overlap with the cache counts); it's omitted when not
    supplied so a caller that only knows the raw counts still degrades cleanly."""
    args: dict[str, Any] = {"model": model, "prompt_tokens": prompt_tokens}
    if cache_read_tokens or cache_creation_tokens:
        args["cache_read_tokens"] = int(cache_read_tokens)
        args["cache_creation_tokens"] = int(cache_creation_tokens)
        if uncached_input_tokens is not None:
            args["uncached_input_tokens"] = int(uncached_input_tokens)
    return args


# ---------------------------------------------------------------------------
# Hashing — spec §7.2
# ---------------------------------------------------------------------------

def _canonical_bytes(value: Any) -> bytes:
    """
    Return the canonical byte representation of a value for SHA-256 hashing.

    Convention (spec §7.2):
    - Structured (dict/list): compact JSON → UTF-8
    - str: UTF-8 directly
    - bytes: raw bytes
    - Everything else: compact JSON → UTF-8

    Two agents hashing the same logical content MUST produce the same digest.
    """
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    # Structured value: canonical JSON, no extra whitespace
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Blob storage — spec §3, §7.3
# ---------------------------------------------------------------------------

def _write_blob(data: bytes) -> tuple[str, int]:
    """Write a blob to the local blob store. Returns (sha256, size_bytes).

    Blob is written before the event is appended (blob-first atomicity).
    Missing blobs on replay are a ledger integrity failure (spec §7.3).
    """
    digest = _sha256(data)
    prefix = digest[:2]
    dest = _blob_dir() / prefix / digest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return digest, len(data)

    # Atomic write: tmp file → fsync → rename. A concurrent writer landing the
    # same blob first is fine — os.replace is atomic and the content is
    # content-addressed, so the result is identical either way.
    tmp = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
    return digest, len(data)


def blob_path_for(ref: str) -> Path:
    """On-disk path of a content-addressed blob. Accepts "sha256:<hex>" or a
    bare hex digest. Mirrors _write_blob's shard layout ({prefix}/{digest})."""
    digest = ref[len("sha256:"):] if ref.startswith("sha256:") else ref
    return _blob_dir() / digest[:2] / digest


def read_blob(ref: str) -> bytes:
    """Return the exact sealed bytes for a content-ref, re-verifying the sha256.

    This is the READ side of _write_blob — the SAME store, no second copy. A
    missing blob or an on-disk corruption is a ledger integrity failure and is
    raised loudly (spec §7.3) rather than returning wrong bytes silently.
    """
    if not isinstance(ref, str):
        raise ValueError(f"blob ref must be a string, got {type(ref).__name__}")
    digest = ref[len("sha256:"):] if ref.startswith("sha256:") else ref
    # Validate BEFORE building any path: a ref must be a 64-char lowercase hex
    # sha256. This closes path-traversal via a crafted ref (e.g. "../../etc/..")
    # and a None/garbage ref, before `digest` is ever interpolated into a path.
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError(f"invalid blob ref (expected a 64-char hex sha256): {ref!r}")
    path = blob_path_for(digest)
    try:
        data = path.read_bytes()
    except FileNotFoundError as e:
        raise ValueError(f"blob not found: sha256:{digest}") from e
    actual = _sha256(data)
    if actual != digest:
        raise ValueError(
            f"blob integrity failure: sha256 mismatch for {digest} "
            f"(on-disk hashes to {actual})"
        )
    return data


# ---------------------------------------------------------------------------
# Content-ref helpers — spec §3
# ---------------------------------------------------------------------------

def _maybe_content_ref(
    value: Any,
    label: str,
    payload_refs: list[dict],
) -> Any:
    """
    If `value` serialises to more than CONTENT_REF_THRESHOLD_BYTES, write it
    to the blob store and return a content-ref sentinel dict. Otherwise return
    the value unchanged.

    Uses canonical byte representation per spec §7.2 so two agents hashing the
    same content produce the same SHA-256.
    """
    data = _canonical_bytes(value)
    if len(data) <= CONTENT_REF_THRESHOLD_BYTES:
        return value

    sha256, size_bytes = _write_blob(data)
    payload_refs.append({"sha256": sha256, "size_bytes": size_bytes, "label": label})
    return {"_ref": f"sha256:{sha256}", "size_bytes": size_bytes}


def _build_body(
    tool_name: str,
    args: Any,
    result: Any,
    success: bool,
    duration_ms: int,
    triggered_by: "int | None",
    source_agent: str,
) -> "tuple[dict, list[dict]]":
    """Assemble the common event body: redact (BEFORE blob-extraction — secrets
    must never reach the shareable journal/blob store), apply the 1 KB
    content-ref threshold, and return (body, payload_refs). Chain fields
    (seq_id/prev_hash/entry_hash) are added by the locally-chaining clients,
    not here."""
    payload_refs: list[dict] = []
    args = to_number_domain(redact(args))
    result = to_number_domain(redact(result))
    safe_args = _maybe_content_ref(args, f"{tool_name}.args", payload_refs)
    safe_result = _maybe_content_ref(result, f"{tool_name}.result", payload_refs)
    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source_agent": source_agent,
        "tool_name": tool_name,
        "args": safe_args,
        "result": safe_result,
        "payload_refs": payload_refs,
        "success": success,
        "duration_ms": duration_ms,
    }
    if triggered_by is not None:
        body["triggered_by"] = triggered_by
    return body, payload_refs


# ---------------------------------------------------------------------------
# Background writer — spec §7.5
# ---------------------------------------------------------------------------

class _LedgerWriter(threading.Thread):
    """
    Daemon thread that drains the write queue one request at a time.

    Exactly one HTTP request is in-flight at any moment, preserving the order
    in which events were enqueued — and therefore the seq_id ordering that
    triggered_by depends on (spec §7.5).
    """

    def __init__(self, endpoint: str, timeout_secs: float) -> None:
        super().__init__(daemon=True, name="korg-ledger-writer")
        self._endpoint = endpoint
        self._timeout = timeout_secs
        self._q: queue.Queue[dict | None] = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._seq_results: dict[int, int] = {}  # enqueue_id → seq_id
        self._enqueue_counter = 0
        self._lock = threading.Lock()
        self.start()

    def enqueue(self, body: dict) -> None:
        """Put a request body on the queue. Non-blocking; drops oldest if full."""
        try:
            self._q.put_nowait(body)
        except queue.Full:
            # Queue full means korg has been unreachable for >256 events.
            # Drop oldest (get + discard) then enqueue new item.
            try:
                self._q.get_nowait()
                self._q.task_done()
            except queue.Empty:
                pass
            logger.warning(
                "[korg] write queue full (%d slots) — oldest event dropped. "
                "Ledger integrity is best-effort while korg is unreachable.",
                _QUEUE_MAXSIZE,
            )
            try:
                self._q.put_nowait(body)
            except queue.Full:
                pass  # extremely unlikely; give up on this event

    def stop(self) -> None:
        """Signal the writer thread to exit cleanly."""
        self._q.put(None)  # sentinel

    def run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                self._q.task_done()
                break
            try:
                resp = requests.post(
                    self._endpoint,
                    json=item,
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                seq_id = resp.json().get("seq_id")
                logger.debug("[korg] recorded %s → seq=%s", item.get("tool_name"), seq_id)
            except Exception as exc:
                logger.warning("[korg] write failed (%s): %s", item.get("tool_name"), exc)
            finally:
                self._q.task_done()


# ---------------------------------------------------------------------------
# Ledger client
# ---------------------------------------------------------------------------

class KorgLedgerClient:
    """
    Serialized, non-blocking client for posting AgentToolCall events to korg.

    Serialized: exactly one HTTP request in-flight at a time via background
    thread. This preserves causal ordering of seq_ids (spec §7.5).

    Non-blocking: record_tool_call() returns immediately. The agent loop is
    never delayed by ledger writes or korg availability.

    Usage::

        client = KorgLedgerClient()

        # Root event — the user's prompt (triggered_by=None)
        root_seq = client.record_user_prompt("add a /healthz endpoint")

        # Then for each tool call, pass the triggering seq_id
        seq = client.record_tool_call(
            tool_name="Edit",
            args={"file_path": "src/routes.py", ...},
            result={"success": True},
            success=True,
            duration_ms=142,
            triggered_by=root_seq,
        )
    """

    def __init__(
        self,
        base_url: str | None = None,
        source_agent: str | None = None,
        timeout_secs: float = 2.0,
    ) -> None:
        self.base_url = (base_url or _korg_url()).rstrip("/")
        self.source_agent = source_agent or _agent_identity()
        self.timeout_secs = timeout_secs
        self._endpoint = f"{self.base_url}/api/agent/tool-call"
        self._available: bool | None = None  # None = not yet probed
        self._writer: _LedgerWriter | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record_tool_call(
        self,
        tool_name: str,
        args: Any,
        result: Any,
        success: bool,
        duration_ms: int,
        triggered_by: int | None = None,
    ) -> None:
        """
        Enqueue one AgentToolCall event. Returns immediately.

        The event is written by the background thread in enqueue order,
        preserving causal ordering. Failures are logged, never raised.

        Note: returns None (not a seq_id) because the write is async.
        To chain triggered_by, use record_user_prompt() and record_llm_call()
        which return seq_ids synchronously via a blocking probe call.
        See agent_event_spec.md §7.5 for the ordering rationale.
        """
        if not self._is_available():
            return

        body, _refs = _build_body(
            tool_name, args, result, success, duration_ms,
            triggered_by, self.source_agent,
        )
        self._get_writer().enqueue(body)

    def record_user_prompt(self, prompt: str, triggered_by: int | None = None) -> int | None:
        """
        Emit the user_prompt event synchronously.

        This is synchronous because we need the seq_id to wire triggered_by on
        the first LLM event. Blocks for at most timeout_secs. Returns the
        assigned seq_id, or None if korg is unavailable.

        `triggered_by` is None for a top-level session (a true root), or the
        parent's seq_id when this prompt is a SUBAGENT spawned by another run —
        that chains the whole multi-agent tree into one causal DAG.
        """
        return self._post_sync(
            tool_name="user_prompt",
            args={"prompt": prompt},
            result={},
            success=True,
            duration_ms=0,
            triggered_by=triggered_by,
        )

    def record_llm_call(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        duration_ms: int,
        triggered_by: int | None,
        assistant_text: str | None = None,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        uncached_input_tokens: int | None = None,
    ) -> int | None:
        """
        Emit an LLM inference event synchronously.

        Synchronous because all parallel tool calls from the same LLM response
        need triggered_by=<this seq_id>. Blocks for at most timeout_secs.
        Returns the assigned seq_id, or None if korg is unavailable.

        v0.3.2: pass `assistant_text` so the reply text lands on the event's
        `result` field — downstream consumers (KorgChat /recall, audit
        replay) can then grep the journal for what the model actually said,
        not just token counts. None preserves the v0.3.1 on-disk shape.

        Cache: the disjoint prompt-cache breakdown (read/creation/uncached) rides
        on the args when caching was active, so a cache hit is provable from the
        ledger and the dollar-cost can price cached tokens correctly. Omitted on a
        cold turn — the on-disk shape is unchanged.
        """
        result: dict[str, Any] = {"completion_tokens": completion_tokens}
        if assistant_text is not None:
            result["text"] = assistant_text
        return self._post_sync(
            tool_name="llm_inference",
            args=_llm_call_args(model, prompt_tokens, cache_read_tokens,
                                cache_creation_tokens, uncached_input_tokens),
            result=result,
            success=True,
            duration_ms=duration_ms,
            triggered_by=triggered_by,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _post_sync(
        self,
        tool_name: str,
        args: Any,
        result: Any,
        success: bool,
        duration_ms: int,
        triggered_by: int | None,
    ) -> int | None:
        """Blocking post — used only for root/llm events that need the seq_id back."""
        if not self._is_available():
            return None

        payload_refs: list[dict] = []
        args = redact(args)  # never let a credential reach the (shareable) journal
        result = redact(result)
        safe_args = _maybe_content_ref(args, f"{tool_name}.args", payload_refs)
        safe_result = _maybe_content_ref(result, f"{tool_name}.result", payload_refs)

        body: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "source_agent": self.source_agent,
            "tool_name": tool_name,
            "args": safe_args,
            "result": safe_result,
            "payload_refs": payload_refs,
            "success": success,
            "duration_ms": duration_ms,
        }
        if triggered_by is not None:
            body["triggered_by"] = triggered_by

        try:
            resp = requests.post(self._endpoint, json=body, timeout=self.timeout_secs)
            resp.raise_for_status()
            seq_id: int = resp.json()["seq_id"]
            logger.debug("[korg] sync recorded %s → seq=%d", tool_name, seq_id)
            return seq_id
        except Exception as exc:
            logger.warning("[korg] sync write failed (%s): %s", tool_name, exc)
            return None

    def _get_writer(self) -> _LedgerWriter:
        if self._writer is None:
            self._writer = _LedgerWriter(self._endpoint, self.timeout_secs)
        return self._writer

    def _is_available(self) -> bool:
        if self._available is True:
            return True
        if self._available is False:
            return False

        try:
            r = requests.get(
                f"{self.base_url}/api/metrics",
                timeout=self.timeout_secs,
            )
            self._available = r.status_code == 200
        except Exception:
            self._available = False
            logger.info(
                "[korg] ledger unavailable at %s — tool calls will not be recorded. "
                "Start korg with --web to enable ledger integration.",
                self.base_url,
            )

        return bool(self._available)


# ---------------------------------------------------------------------------
# In-process bridge client (v0.3.0). Same public API as KorgLedgerClient but
# writes via the PyO3 `korg_bridge` extension instead of HTTP. No background
# thread, no queue, no server dependency — the write happens inline and the
# returned seq_id is the journal's actual assignment.
# ---------------------------------------------------------------------------


class KorgBridgeClient:
    """In-process equivalent of KorgLedgerClient.

    Constructed when the `korg_bridge` Python extension is importable. Same
    three public methods as the HTTP client so call sites can swap freely.
    Each method is synchronous because the Rust side is microsecond-scale;
    the background queue the HTTP client needed exists to hide HTTP latency,
    which doesn't apply here.

    The on-disk journal format is identical to what korg-server writes via
    HTTP — a server can be launched against the same journal after the fact.
    """

    def __init__(
        self,
        journal_path: str | None = None,
        source_agent: str | None = None,
    ) -> None:
        import korg_bridge  # local import: only required when this path is used

        journal_path = journal_path or os.environ.get(
            "KORG_JOURNAL_PATH", str(Path(".korg") / "journal.json")
        )
        self.source_agent = source_agent or _agent_identity()
        self._bridge = korg_bridge.Bridge(journal_path)

    def record_tool_call(
        self,
        tool_name: str,
        args: Any,
        result: Any,
        success: bool,
        duration_ms: int,
        triggered_by: int | None = None,
    ) -> int:
        payload_refs: list[dict] = []
        args = redact(args)  # never let a credential reach the (shareable) journal
        result = redact(result)
        safe_args = _maybe_content_ref(args, f"{tool_name}.args", payload_refs)
        safe_result = _maybe_content_ref(result, f"{tool_name}.result", payload_refs)
        # v0.3.1: payload_refs flow-through. _maybe_content_ref has already
        # written any large blob bytes to .korg/blobs/ and populated this
        # list with ContentRef dicts ({sha256, size_bytes, label}). The
        # bridge now records them on the event itself so the journal carries
        # a complete index — matching what the HTTP path has always done.
        return self._bridge.record_tool_call(
            source_agent=self.source_agent,
            tool_name=tool_name,
            args=safe_args,
            result=safe_result,
            success=success,
            duration_ms=int(duration_ms),
            triggered_by=triggered_by,
            payload_refs=payload_refs,
        )

    def record_user_prompt(self, prompt: str, triggered_by: int | None = None) -> int:
        # Subagent roots pass the parent's seq so the multi-agent run is one DAG.
        # Forward-compatible: older bridges without the param degrade to a root.
        if triggered_by is None:
            return self._bridge.record_user_prompt(prompt)
        try:
            return self._bridge.record_user_prompt(prompt, triggered_by)
        except TypeError:
            return self._bridge.record_user_prompt(prompt)

    def record_llm_call(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        duration_ms: int,
        triggered_by: int | None,
        assistant_text: str | None = None,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        uncached_input_tokens: int | None = None,
    ) -> int:
        """v0.3.2: forward `assistant_text` to the bridge so the reply text
        lands on the event's `result.text`. Matches the HTTP client's new
        signature so callers stay uniform regardless of which transport
        get_default_client() chose.

        Cache: forward the prompt-cache breakdown when the (Rust) bridge accepts it.
        An older bridge without those params raises TypeError — we degrade to the
        pre-cache call (the breakdown is simply absent on that transport), exactly as
        record_user_prompt degrades for the triggered_by param. The local-journal and
        HTTP transports carry it regardless."""
        base = dict(
            model=model,
            prompt_tokens=int(prompt_tokens),
            completion_tokens=int(completion_tokens),
            duration_ms=int(duration_ms),
            triggered_by=triggered_by,
            source_agent=self.source_agent,
            assistant_text=assistant_text,
        )
        if cache_read_tokens or cache_creation_tokens:
            try:
                return self._bridge.record_llm_call(
                    cache_read_tokens=int(cache_read_tokens),
                    cache_creation_tokens=int(cache_creation_tokens),
                    uncached_input_tokens=(None if uncached_input_tokens is None
                                           else int(uncached_input_tokens)),
                    **base,
                )
            except TypeError:
                pass  # older bridge: drop the cache fields, keep the event
        return self._bridge.record_llm_call(**base)


# ---------------------------------------------------------------------------
# Local append-only JSONL journal (Gate D — durable, no silent no-op).
# When neither the Rust bridge nor a korg server is available, events are still
# persisted to a local JSONL file with real, monotonic seq_ids — so root_seq is
# never None, the causal DAG always exists, rewind/audit work offline, and the
# recall reader (src/recall.py) can read it back. Same 3-method API.
# ---------------------------------------------------------------------------


class LocalJournalClient:
    """Synchronous, file-backed ledger. Durable across restarts (seq counter is
    recovered from the file). The on-disk shape is the flat event dict the recall
    reader normalizes (tool_name/args/result/triggered_by/seq_id)."""

    def __init__(self, journal_path: str | None = None, source_agent: str | None = None) -> None:
        self.path = Path(journal_path or os.environ.get(
            "KORG_JOURNAL_PATH", str(Path(".korg") / "journal.jsonl")))
        self.source_agent = source_agent or _agent_identity()
        self._lock = threading.Lock()
        self._key = _ledger_hmac_key()
        self._seq, self._last_hash = self._recover_state()

    def _recover_state(self) -> tuple:
        """Recover (max_seq, chain_head_hash) so a restart continues the same
        hash-chain instead of forking a fresh one from GENESIS."""
        if not self.path.exists():
            return 0, GENESIS_HASH
        mx, last_hash = 0, GENESIS_HASH
        try:
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                try:
                    mx = max(mx, int(ev.get("seq_id", 0)))
                except (ValueError, TypeError):
                    pass
                if ev.get("entry_hash"):
                    last_hash = ev["entry_hash"]
        except OSError:
            return 0, GENESIS_HASH
        return mx, last_hash

    def _append(self, tool_name, args, result, success, duration_ms, triggered_by) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
            event, _refs = _build_body(
                tool_name, args, result, success,
                int(duration_ms), triggered_by, self.source_agent,
            )
            event["seq_id"] = seq
            event["prev_hash"] = self._last_hash
            event["entry_hash"] = chain_hash(event, key=self._key)
            self._last_hash = event["entry_hash"]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a") as f:
                f.write(json.dumps(event) + "\n")
            return seq

    def record_user_prompt(self, prompt: str, triggered_by: int | None = None) -> int:
        return self._append("user_prompt", {"prompt": prompt}, {}, True, 0, triggered_by)

    def record_llm_call(self, model, prompt_tokens, completion_tokens, duration_ms,
                        triggered_by, assistant_text=None, cache_read_tokens=0,
                        cache_creation_tokens=0, uncached_input_tokens=None) -> int:
        result: dict[str, Any] = {"completion_tokens": completion_tokens}
        if assistant_text is not None:
            result["text"] = assistant_text
        args = _llm_call_args(model, prompt_tokens, cache_read_tokens,
                              cache_creation_tokens, uncached_input_tokens)
        return self._append("llm_inference", args, result, True, duration_ms, triggered_by)

    def record_tool_call(self, tool_name, args, result, success, duration_ms,
                         triggered_by=None) -> int:
        return self._append(tool_name, args, result, success, int(duration_ms), triggered_by)


# ---------------------------------------------------------------------------
# In-memory chain-faithful ledger (no I/O — canonical test double)
# ---------------------------------------------------------------------------


class InMemoryLedgerClient:
    """Chain-faithful in-memory ledger: same redact/content-ref/body/hash-chain as
    LocalJournalClient, but appends to a list instead of a file. `.events` passes
    verify_chain (byte-integrity) AND verify_dag (causal structure) with no I/O.
    The canonical test double — record an event, then verify the chain. Atomic
    (locked), so it is NOT a stand-in for the deliberately-racy mock in
    tests/test_concurrency.py."""

    def __init__(self, source_agent: str | None = None, key: bytes | None = None) -> None:
        self.events: list[dict] = []
        self.source_agent = source_agent or _agent_identity()
        self._key = key
        self._seq = 0
        self._last_hash = GENESIS_HASH
        self._lock = threading.Lock()

    def _append(self, tool_name, args, result, success, duration_ms, triggered_by) -> int:
        with self._lock:
            self._seq += 1
            event, _refs = _build_body(tool_name, args, result, success,
                                       int(duration_ms), triggered_by, self.source_agent)
            event["seq_id"] = self._seq
            event["prev_hash"] = self._last_hash
            event["entry_hash"] = chain_hash(event, key=self._key)
            self._last_hash = event["entry_hash"]
            self.events.append(event)
            return self._seq

    def record_user_prompt(self, prompt: str, triggered_by: int | None = None) -> int:
        return self._append("user_prompt", {"prompt": prompt}, {}, True, 0, triggered_by)

    def record_llm_call(self, model, prompt_tokens, completion_tokens, duration_ms,
                        triggered_by, assistant_text=None, cache_read_tokens=0,
                        cache_creation_tokens=0, uncached_input_tokens=None) -> int:
        result: dict[str, Any] = {"completion_tokens": completion_tokens}
        if assistant_text is not None:
            result["text"] = assistant_text
        args = _llm_call_args(model, prompt_tokens, cache_read_tokens,
                              cache_creation_tokens, uncached_input_tokens)
        return self._append("llm_inference", args, result, True, duration_ms, triggered_by)

    def record_tool_call(self, tool_name, args, result, success, duration_ms,
                         triggered_by=None) -> int:
        return self._append(tool_name, args, result, success, duration_ms, triggered_by)


# ---------------------------------------------------------------------------
# Module-level default client (lazily initialised)
# ---------------------------------------------------------------------------

_default_client: "KorgLedgerClient | KorgBridgeClient | LocalJournalClient | None" = None


class ThreadSafeLedger:
    """Serializes all writes to an inner ledger client behind one lock.

    The concurrency contract for korgantic's parallel() fan-out: N subagents
    write ONE journal at once. The Rust registry's seq_id assignment is a
    non-atomic `last_seq_id += 1` guarded only by an external mutex (a known
    footgun); wrapping the Python client here makes every record_* call atomic,
    so concurrent writers can't collide a seq or drop an event — the causal DAG
    stays well-formed. Same three-method API, so it's a drop-in for run_task.

    ASSUMPTION: callers must route ALL ledger writes through this wrapper (i.e.
    through self.ledger). A direct call to the inner client bypasses the lock and
    can corrupt the DAG. run_task satisfies this — it only writes via self.ledger.
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self._lock = threading.RLock()

    def record_user_prompt(self, prompt, triggered_by=None):
        with self._lock:
            return self._inner.record_user_prompt(prompt, triggered_by=triggered_by)

    def record_llm_call(self, **kwargs):
        with self._lock:
            return self._inner.record_llm_call(**kwargs)

    def record_tool_call(self, **kwargs):
        with self._lock:
            return self._inner.record_tool_call(**kwargs)


# ---------------------------------------------------------------------------
# Tamper-evident hash-chain — turns a well-formed DAG into a *provably intact*
# one. verify_dag answers "is the causal structure sound?"; verify_chain answers
# "has anyone touched the bytes since they were written?".
# ---------------------------------------------------------------------------

# The tamper-evident hash-chain is the korg-ledger@v1 spec — owned by the
# reference module, not by korgex. We import it so korgex (and the Rust core,
# idea #2) verify against ONE definition + the same conformance vectors.
from src.ledger_spec import (  # noqa: E402,F401  (re-exported for back-compat)
    GENESIS_HASH,
    SPEC_VERSION,
    canonicalize,
    chain_hash,
    rewind_events,
    to_number_domain,
    verify_chain,
    verify_dag,
)


def _ledger_hmac_key() -> bytes | None:
    """Optional HMAC key (KORG_LEDGER_HMAC_KEY). Present → chain is tamper-PROOF
    (unforgeable without the key); absent → tamper-EVIDENT against a trusted tip."""
    k = os.environ.get("KORG_LEDGER_HMAC_KEY")
    return k.encode("utf-8") if k else None


def load_journal_raw(path: str) -> list:
    """Load journal events RAW (no normalization — entry_hash/prev_hash survive)
    from EITHER on-disk shape: a single JSON array (the live bridge/default ledger
    writes a pretty-printed array) or JSON Lines (LocalJournalClient). Tries the
    whole-file array first, then falls back to line-by-line.

    recall.load_events does the same shape-detection but FLATTENS events, dropping
    entry_hash, so anything that recomputes the chain (verify) must use THIS."""
    raw = Path(path).read_text()
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else [data]
    except (json.JSONDecodeError, ValueError):
        events = []
        for line in raw.splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        return events


def verify_journal_file(path: str, key: bytes | None = None) -> list:
    """verify_chain + verify_dag over a journal on disk, so a single call proves
    both structural soundness AND byte-level integrity. Reads either on-disk shape
    via load_journal_raw."""
    events = load_journal_raw(path)
    return verify_dag(events) + verify_chain(events, key=key)


def get_default_client():
    """Return the process-wide default ledger client (created on first call).

    Durability ladder (Gate D — never a silent no-op): in-process Bridge if the
    korg_bridge extension is importable → HTTP client if a korg server is actually
    reachable → otherwise a LocalJournalClient that persists to a local JSONL file
    with real seq_ids. Force a path with KORGEX_LEDGER=bridge|http|local."""
    global _default_client
    if _default_client is None:
        force = os.environ.get("KORGEX_LEDGER", "auto").lower()
        if force == "http":
            _default_client = KorgLedgerClient()
        elif force == "bridge":
            _default_client = KorgBridgeClient()
        elif force == "local":
            _default_client = LocalJournalClient()
        else:
            try:
                _default_client = KorgBridgeClient()
                logger.info("[korg] using in-process bridge for ledger writes")
            except ImportError:
                http = KorgLedgerClient()
                if http._is_available():
                    _default_client = http
                    logger.info("[korg] korg_bridge not installed; using HTTP ledger client")
                else:
                    _default_client = LocalJournalClient()
                    logger.info("[korg] no bridge/server; using durable local JSONL journal at %s",
                                _default_client.path)
    return _default_client

