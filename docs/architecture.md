# Architecture and system boundaries

## System split

This case describes two deliberately separate execution domains:

| Domain | Default database | Data class | Network dependencies |
|---|---|---|---|
| Public query demo | `demo_kb.db` | 8 synthetic cases, 2 synthetic recipes, 2 project guides | none; optional trusted Ollama endpoint |
| Private corpus preparation | `intake_kb.db` | reviewed working records and minimal replay state | Telegram during fetch; explicitly trusted model recipient during extraction/enrichment |

Both database files are ignored. The public database is rebuilt from the tracked text fixture `data/sample_cases.json`; the private database is never a publication artifact. The launchers explicitly set the demo path, so they cannot inherit the intake default accidentally.

## Dependency and build boundary

Four universal SHA-256 lock graphs keep different exposure paths explicit:

| Lock graph | Purpose | Artifact policy |
|---|---|---|
| `requirements.txt` | public query runtime | wheels only |
| `requirements-private.txt` | runtime plus optional Telegram intake | wheels except pinned `pyaes==1.6.1` |
| `requirements-dev.txt` | runtime plus tests, audit, and lock tooling | wheels only |
| `requirements-build.txt` | controlled backend for the `pyaes` build | hash-locked wheels only |

`pyaes` is the sole source-distribution exception because the pinned release has
no wheel. Its source archive remains version- and hash-pinned. Build isolation is
disabled only after the separate build graph has installed pinned `pip`,
`setuptools`, `wheel`, and `packaging` artifacts; no unpinned backend is fetched
during the private install. Package-cache reuse is disabled for that step, so an
older derived wheel cannot bypass the controlled build. The exact lock regeneration policy is documented in
[CONTRIBUTING.md](../CONTRIBUTING.md).

CI installs and consistency-checks the runtime and development wheel graphs,
audits the pinned versions in all four lockfiles in one strict, hash-required, resolver-disabled
`pip-audit` invocation, and separately installs the private graph in four
Ubuntu/Windows and Python 3.11/3.12 combinations using the controlled `pyaes`
build path.

## Query-time runtime

```text
HTTP question
  -> synthetic-database guard
  -> QueryRouter: deterministic intent/entity/source policy
  -> bounded FTS5/BM25 retrieval
  -> optional embedding retrieval
  -> reciprocal rank fusion
  -> deterministic composer or one optional answer-generation call
  -> structured JSON or SSE events
  -> dependency-free browser UI
```

Telegram and offline agents are absent from this runtime. If Ollama or its embedding model is unavailable, the request falls back to the deterministic BM25 path. API inputs use bounded closed schemas; a pure ASGI receive boundary rejects a malformed `Content-Length`, more than 16 KiB of actually streamed request data, or a pathological continuation-message sequence before FastAPI/Pydantic parsing. FTS syntax is tokenized and parameterized before `MATCH`.

The public API inspects every database row for the full synthetic marker contract. A non-synthetic or malformed record blocks all knowledge endpoints. Private inspection requires an explicit environment opt-in, a loopback peer, a literal loopback `Host`, an exact same-origin `Origin` when that header is present, and a constant-time match against a per-launch capability token. Reverse-proxy deployments are deliberately outside this local authorization model.

## Offline corpus preparation

The historical working project used local agents only as bounded stage workers:

```text
explicit source range
  -> read pages and recover reply ancestry
  -> merge replay snapshot across runs
  -> strict structured extraction
  -> human review by default
  -> evidence / confidence / privacy / version checks
  -> duplicate review
  -> transactional case + event + snapshot write
  -> human-controlled publication decision
```

They were not named expert personas and are not distributed runtime services. The public repository omits their prompts/configuration and the source corpus. It retains a smaller, inspectable implementation of the important data-engineering mechanics.

### Replay and failure semantics

- Checkpoint keys combine the target database namespace with a hash of Telegram's immutable peer type/ID; mutable aliases are not persisted for new state. File locking plus read-modify-replace preserves monotonic progress across cooperating processes.
- The forward high-watermark advances only from page messages, never from ancestor context.
- A case update, event disposition, and minimal replay snapshot commit together. The JSON checkpoint advances afterwards; a durable content fingerprint suppresses reprocessing if that final write fails.
- The normal ancestor fetch is bounded. An incomplete thread enters a durable retry queue with progressively deeper, attempt-capped recovery and a terminal dead-letter disposition rather than becoming searchable without its question.
- Snapshot size and per-message limits prevent one thread from growing without bound.
- The private operating model is one intake writer per database/state pair in an owner-only local directory. Cross-process state-file locking does not turn the portfolio implementation into a general multi-writer service.
- Extractor and enrichment outputs use closed schemas, field/type/size limits, and normalized JSON. Deterministically invalid outputs are quarantined by reason code; transient model/network failures enter bounded durable retry and do not retire a previously approved case.
- When an observed source changes, its stable case ID is reused and derived enrichment is invalidated only after approval. Off-topic, incomplete, oversized, deterministically invalid, or quarantined revisions update the latest disposition while the last approved case remains in FTS/API. Only an explicit human reviewer rejection sets `is_published=0`; the canonical row and event reference remain for audit, and a later approved revision can republish the same ID. Edits/deletes below the forward high-watermark require an explicit overlap/rescan and are not discovered automatically.

## Storage contract

`cases` is the canonical table at a grain of one reusable migration problem and reviewed resolution. `is_published` controls visibility. `cases_fts` is an external-content FTS5 index; conditional insert/update/delete triggers index published rows only.

`ingestion_events` stores the latest content fingerprint, disposition, and case reference for a stable event key; it is an operational ledger, not immutable revision history. `ingestion_thread_messages` is a bounded local replay cache using pseudonymous message keys. `ingestion_retries` preserves incomplete or transiently failed work across a forward checkpoint. `case_similarities` stores optional related-record edges.

The synthetic builder creates a uniquely named sibling temporary database instead of a predictable shared filename. It checks the complete marker/data contract used by the runtime, source/canonical counts, the FTS5 integrity command, and representative `MATCH` coverage for every published record. It writes a fixed synthetic timestamp, requires a successful WAL checkpoint, closes and reopens the exact artifact for a second full validation, checkpoints again, refuses any non-empty temporary WAL, and only then atomically replaces the destination base file. It refuses to start or publish while a destination `-wal`, `-shm`, or `-journal` sidecar exists: replaying such a WAL could overlay the validated artifact, while deleting it could discard committed state. A busy checkpoint, destination sidecar, or validation failure leaves the existing destination family untouched and removes temporary sidecars. Because a filesystem cannot atomically replace the whole SQLite family, callers must stop readers and writers for the duration of a rebuild; the final sidecar check narrows but cannot eliminate a cross-process race. For a fixed input and SQLite runtime, repeated builds are byte-identical; the tracked JSON input and validated logical invariants remain the cross-runtime reproducibility contract.

## Retrieval and answer contract

- A version filter keeps version-agnostic records, uses exact normalized membership for scoped records, excludes obsolete workarounds at/after `fixed_in_version`, and remains active during query broadening.
- Routed subject constraints produce lexical candidates ranked with weighted BM25. When embeddings are materialized, BM25 and cosine candidates are merged with reciprocal rank fusion (`k=60`), which can change the final order. Source preference is only a tie-breaker inside a comparable relevance band and never bypasses the version filter.
- Related IDs are returned only when the target record is still published.
- Every substantive answer exposes the records that support its text, their source category, synthetic marker, and confidence. The deterministic contract also includes version notes, risks, clarification prompts, and a QA checklist.
- For SSE, metadata arrives before answer text. Generated text is bounded, buffered, and contract-validated before one token event is released. If generation fails, the API sends a complete source-backed deterministic replacement rather than leaving a plausible partial answer. Optional query embedding is a separate retrieval call.

## Local model configuration

No model is required for the public demo. To enable optional local answer generation:

```bash
ollama serve
ollama pull qwen3:14b

# Required for any plaintext loopback model payload:
# PowerShell: $env:KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL="1"
# POSIX:      export KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL=1
```

Defaults are documented in `.env.example`:

```text
OLLAMA_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3:14b
EMBED_MODEL=nomic-embed-text
```

`qwen3:14b` requires substantial local memory; `OLLAMA_MODEL` may name a smaller compatible model. An `OLLAMA_URL` override is a trust-boundary decision: the selected recipient receives the question and retrieved context. The value must be a bare `http://` or `https://` origin containing only a valid host/IP and optional port; user information, paths, queries, fragments, controls, and malformed ports fail before transport or private-database work. The same canonicalizer guards answer generation, embeddings, intake extraction, and enrichment. Every Ollama transport disables ambient `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` discovery and rejects redirects, so the validated origin—not an invisible proxy or redirect target—is the recipient. Public diagnostics reduce it to a generic loopback/configured label and an exception class, never scheme, host, port, response body, or prompt text. HTTPX-based calls still honor an explicitly configured `SSL_CERT_FILE` or `SSL_CERT_DIR` for private HTTPS certificate authorities.

Every model payload uses the same release gate, including a synthetic-demo question because user-entered text may still be sensitive. Certificate-validated HTTPS is allowed. Plaintext HTTP is denied unless its host is literally `127.0.0.1`, `localhost`, or `::1` and the operator sets `KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL=1` at call time. Remote plaintext HTTP is always denied. The acknowledgement is appropriate only on an isolated, single-user host: loopback prevents a network hop but does not authenticate another same-user process. The deterministic public path never needs this acknowledgement.

The native Ollama client bounds non-stream JSON at 1 MiB, streaming wire data at 2 MiB, each NDJSON line at 256 KiB, generated UTF-8 text at 1 MiB, and the think-filter buffer/feed at 256 Ki characters. It also limits reads, records, content chunks, and requests at most 2,048 generated tokens. Limits apply before full JSON/NDJSON materialization; an oversized or malformed reply becomes a safe deterministic fallback or a bounded retry/quarantine outcome.

HTTPX-based JSON sinks force identity encoding, read raw 16 KiB chunks, cap chunk count, and compare both strict `Content-Length` and cumulative bytes before UTF-8/JSON decoding. Query/enrichment embeddings are capped at 64 KiB, metadata enrichment at 128 KiB, and intake extraction at 256 KiB; downstream field and vector validation remains a second boundary. The recipient gate runs both at workflow preflight and immediately before each payload-bearing transport, so a direct client caller cannot bypass it.

The one-command public launcher rebuilds `demo_kb.db` with `embedding=NULL`, so its default retrieval path is BM25-only. Vector enrichment and RRF are implemented and covered by automated fixtures, but pulling `nomic-embed-text` alone does not activate them. The enrichment command belongs to the explicit corpus-preparation workflow described below; it is not silently run against the public demo.

## Optional private intake

Credentials are loaded from process environment first and an ignored local `.env` second. Start with a privacy-safe preview; dry-run does not invoke or require model configuration:

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-build.txt
python -m pip install --no-cache-dir --only-binary=:all: --no-binary=pyaes --no-build-isolation --require-hashes -r requirements-private.txt
python -m pip check

# Only for plaintext Ollama on an isolated single-user machine:
# PowerShell: $env:KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL="1"
# POSIX:      export KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL=1

python tools/telegram_intake.py --chat <chat_id> --dry-run
```

Write mode uses `intake_kb.db` by default, enforces an upper batch limit, and asks for batch plus per-record approval. `--ollama-url` selects the extraction recipient and otherwise defaults to the process `OLLAMA_URL` value captured at startup or literal loopback. The workflow canonicalizes that origin once, authorizes it before confirmation/fetch/database/checkpoint work, and passes the same value to every extraction call so an environment change cannot redirect a running batch. `--auto` deliberately bypasses the per-record gate and is a privileged operator choice. `--include-source-provenance` can retain direct message URL/ID only inside a private local KB. Neither mode is part of the public demo launch.

After a private intake database has been created and reviewed, optional metadata and vector enrichment is an explicit operator step:

```bash
ollama pull qwen3:14b
ollama pull nomic-embed-text
python tools/enrich_cases.py --db intake_kb.db --ollama-url http://127.0.0.1:11434
```

The command refuses a missing or unprepared database, resumes missing metadata/embeddings, and keeps transient failures in a bounded retry state. It is intentionally not pointed at `demo_kb.db`: both public launchers rebuild that demo database with `embedding=NULL`, so restarting the one-command demo resets it to the documented BM25-only state.

## Explicit private API inspection

This escape hatch is separate from the public demo. Select the reviewed private database with `KB_DB_PATH`, enable `KB_ALLOW_NON_SYNTHETIC`, and provide a freshly generated ASCII `KB_PRIVATE_ACCESS_TOKEN` of at least 32 characters in the process environment. API clients must send the same value only in the `X-KB-Private-Token` header and connect through a literal `127.0.0.1`, `localhost`, or `[::1]` URL. For the bundled browser, open `http://127.0.0.1:8000/?private=1` and enter the token in the password gate; it is held only in that page's memory. Reload or page exit clears the token, password input, private arrays, rendered details, answer state, and modal before a BFCache snapshot can preserve them. The token must not be placed in a URL, command history, tracked file, or browser storage.

The request is denied if the token is missing or wrong, the socket peer is not loopback, `Host` is an alias or malformed, or a supplied browser `Origin` does not exactly match the loopback scheme, host, and effective port. The stock launchers never enable this mode. This capability is a narrow local inspection control, not a substitute for authentication, TLS, authorization, and rate limiting in a network deployment.

## Failure-mode matrix

| Failure mode | Control |
|---|---|
| Unsupported formula presented as fact | confidence, visible sources, risks, QA checklist |
| Reply quoted without its question | ancestry recovery plus bounded durable retry/dead-letter |
| Duplicate page after crash | stable event key and content fingerprint |
| Observed changed source is unreviewable or fails deterministic validation | new revision is held or quarantined; last approved case remains searchable |
| Human reviewer rejects an observed changed source | tombstone removes the old case from retrieval while retaining the canonical row |
| Temporary model/network outage | retryable state; last approved case is preserved |
| Malformed/oversized model output | strict validation, bounded payloads, poison-record quarantine |
| Oversized raw request or model response | declared and actual byte ceilings apply before framework or JSON/NDJSON parsing; pathological ASGI continuation sequences are bounded |
| FTS query syntax abuse | bounded tokenization and parameterized query |
| LLM or embeddings unavailable | deterministic BM25 fallback |
| Advice crosses version boundary | exact whitelist, agnostic-record semantics, and fixed-version exclusion |
| Private DB selected by public runtime | distinct defaults plus fail-closed marker guard |
| Rebound or forged browser request reaches opted-in private mode | literal loopback Host, exact optional Origin, loopback peer, and per-launch capability token |
| Ambient proxy variables redirect local model traffic | every Ollama transport disables environment proxy discovery |
| Malformed model URL changes the request recipient or path | one shared bare-origin validator runs before every model sink and before enrichment opens the database |
| Private content is sent to an unauthenticated model process | certificate-validated HTTPS, or an explicit isolated-host acknowledgement for literal plaintext loopback; remote plaintext HTTP is always denied |
| Credential/local state is staged | allow-listed tracked-tree scanner plus CI |

## Scope

This is a local knowledge-engineering and decision-support MVP, not a dashboard builder, distributed agent runtime, authentication system, or production-scale vector database. Any non-loopback deployment needs separate authentication, authorization, rate limiting, TLS, and operational controls.
