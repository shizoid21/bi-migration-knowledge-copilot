# BI Migration Knowledge Copilot

[**English**](README.md) · [Русский](README.ru.md)

[![CI](https://github.com/shizoid21/bi-migration-knowledge-copilot/actions/workflows/tests.yml/badge.svg)](https://github.com/shizoid21/bi-migration-knowledge-copilot/actions/workflows/tests.yml) [![Python 3.11–3.12](https://img.shields.io/badge/Python-3.11%E2%80%933.12-3776AB?logo=python&logoColor=white)](https://www.python.org/) [![License: MIT](https://img.shields.io/badge/License-MIT-2ea44f.svg)](LICENSE) [![Data: synthetic demo](https://img.shields.io/badge/Data-synthetic%20demo-6f42c1.svg)](data/sample_cases.json)

**An anonymized, local-first knowledge copilot that turns fragmented BI migration discussions into reviewed, traceable QlikView-to-PIX BI decisions.**

Portfolio case by [Anton Soltan](https://github.com/shizoid21) · Target roles: **BI Developer** · Analytics Engineer · Data Engineer

The reproducible path is deterministic and works without an LLM. Local Ollama generation and vector embeddings are optional extensions.

Stack: Python · SQL · FastAPI · SQLite/FTS5 · BM25/RRF · REST/SSE · JavaScript · pytest · GitHub Actions

## Recruiter summary

**Practical outcome:** instead of rereading a long discussion history, a BI specialist can ask a migration question and receive a traceable answer with its source, confidence, version limits, risks, and an acceptance checklist.

| Recruiter view | Evidence in this repository |
|---|---|
| **Problem** | Migration-critical knowledge was scattered across documentation, discussion threads, and individual experience; an unsupported assumption could silently change a business metric. |
| **Delivered outcome** | A specialist gets an evidence-linked answer and knows what remains uncertain and what must be tested before changing a dashboard or metric. |
| **My scope** | Architecture, data contracts, incremental ingestion, normalization, SQLite/FTS5 retrieval, REST/SSE API, browser UI, tests, and publication controls. |
| **Engineering path** | Bounded ingestion → reply reconstruction → structured review → searchable storage → evidence-aware answer. |
| **Public proof** | A fresh-clone runnable demo using 12 synthetic records, the same core storage/retrieval contracts, automated tests, and no company data or credentials. |

**Reproducible public proof:** the current Windows run collected 821 tests: 819 passed and 2 POSIX-filesystem checks skipped. The synthetic builder verifies all 12 canonical records and their FTS coverage.

Evidence boundary: public demo results are reproducible; working-corpus measurements are self-attested and isolated in the [private snapshot](#self-attested-private-snapshot) and [evidence ledger](docs/evidence.md).

## Product walkthrough

![English synthetic walkthrough: routed question, primary evidence, confidence, risks, and QA checks](docs/demo-ui-en.png)

*English documentation view of the fixed synthetic JOIN/grain example at `/?demo=join&lang=en`; the main demo and knowledge content remain Russian.*

## Run it

Python 3.11–3.12 is the tested range. The launcher creates an isolated environment, installs the complete runtime graph from exact pins and reviewed SHA-256 artifact hashes, builds the ignored synthetic database, and binds the app to loopback only.

```text
Windows:              .\run_demo.bat
macOS/Linux:         ./run_demo.sh
Russian demo:         http://127.0.0.1:8000/?demo=join
English walkthrough:  http://127.0.0.1:8000/?demo=join&lang=en
OpenAPI JSON:         http://127.0.0.1:8000/openapi.json
```

The deterministic path needs no LLM. Optional local generation uses Ollama; the one-command launcher intentionally leaves embeddings disabled. Optional private intake has its own hash-locked profile and an explicit model-recipient trust gate. See [configuration and exact boundaries](docs/architecture.md#local-model-configuration).

## Stack and engineering signal

**Python · SQL · FastAPI · SQLite · FTS5/BM25 · vector embeddings · reciprocal rank fusion (RRF) · Ollama · Telethon · REST · SSE · JavaScript · pytest · GitHub Actions**

- **Data Engineering / ETL-ELT:** bounded incremental ingestion, replay-safe checkpoints, idempotent event keys, transactional writes, quarantine, and synchronized canonical/FTS storage.
- **Analytics Engineering / data modeling:** explicit record grain, contracts, provenance, exact version scope, confidence states, and a manual publication gate.
- **BI migration:** semantic decomposition and acceptance testing for QlikView-to-target migration, model grain, JOIN fan-out, cyclic-model risks, and old-vs-new validation against source data.
- **RAG and retrieval:** deterministic routing, weighted BM25-first search, optional embeddings with observable RRF, retrieval-conditioned generation, and a complete no-LLM fallback.
- **Delivery:** documented REST/SSE contracts, cross-platform CI, regression tests, universal SHA-256 dependency locks, bounded raw/model payloads, capability-gated private inspection, and fail-closed publication checks.

## Architecture

```mermaid
flowchart LR
    subgraph PREP[Offline corpus preparation · private]
        A[Bounded Telegram windows<br/>and approved notes] --> B[Local stage workers<br/>read + reconstruct]
        B --> C[Strict record extraction]
        C --> D[Evidence · confidence<br/>privacy · DQ critique]
        D --> E[Deduplicate + human review]
        E --> F[(intake_kb.db<br/>private)]
    end

    subgraph DEMO[Public runtime · synthetic]
        S[data/sample_cases.json] --> G[Validated atomic build]
        G --> H[(demo_kb.db<br/>ignored)]
        Q[Question] --> I[Deterministic QueryRouter]
        H --> J[FTS5 / BM25]
        H --> K[Optional embeddings]
        I --> J
        I --> K
        J --> L[RRF]
        K --> L
        L --> M[Deterministic composer<br/>or optional Ollama]
        M --> N[FastAPI + browser UI]
    end
```

Telegram is never contacted at query time. Local agents were offline stage workers: they read explicitly bounded discussion windows, restored reply context, extracted records, and performed evidence/privacy/confidence and duplicate review. They were not runtime personas. The public runtime is deterministic routing and retrieval plus, at most, one optional answer-generation call; optional query embedding is a separate retrieval step.

The public repository intentionally excludes the private corpus, agent configuration, company context, user identities, message IDs, credentials, and generated databases. It contains sanitized ingestion building blocks and synthetic fixtures that exercise the same engineering contracts.

## Pipeline and controls

1. **Select and fetch** a bounded range; bind progress to Telegram's immutable peer identity rather than a mutable chat alias.
2. **Reconstruct** reply chains across pages before classifying a discussion as reusable knowledge.
3. **Extract** into one closed schema; hold or quarantine malformed, oversized, or incomplete model output.
4. **Review** structured evidence/confidence/privacy fields at a manual publication gate. The historical offline workflow also performed duplicate and domain critique; that private orchestration is intentionally not shipped as runtime code.
5. **Load atomically** with stable event fingerprints and monotonic, database-scoped checkpoints. A changed source is re-reviewed when it is observed again; only an explicit human reviewer rejection retires the previous searchable case without deleting its canonical row. The event table stores the latest disposition, not an immutable revision history.
6. **Retrieve and answer** with bounded FTS5 input, optional vectors, visible provenance, and deterministic fallback.

The knowledge-record grain is **one reusable migration problem and its reviewed resolution**. Core fields are:

| Field group | Purpose |
|---|---|
| `problem`, `solution`, `example`, `qv_analog` | Reusable migration knowledge |
| `confidence`, `source_type`, `ref` | Evidence and traceability |
| `version_notes`, `affects_versions`, `fixed_in_version` | Version-aware retrieval and warnings |
| `context_summary`, `tags`, `embedding` | Optional semantic enrichment |
| `is_published`, `ingestion_events` | Searchability state and latest processing disposition |
| `case_similarities` | Explainable related-case graph |

SQLite runs in WAL mode with foreign keys and parameterized queries. Conditional insert/update/delete triggers keep the external-content FTS5 index aligned only with published rows.

## Self-attested private snapshot

These values were self-attested locally on 2026-09-04. They describe withheld working artifacts, not the 12-record public fixture, and cannot be independently reproduced from this repository.

| Signal | Recorded value |
|---|---:|
| Messages inspected in one offline mining run | 16,504 |
| Candidates from that run | 263 |
| Merge-ready / duplicate-drop / privacy-or-legal-hold | 224 / 23 / 16 |
| Total searchable working-KB records | 536 |
| Community cases / documentation notes / recipes | 434 / 75 / 27 |
| Canonical / reported FTS content rows | 536 / 536 |
| Embedding pilot / materialized similarity links | 19 / 109 |

The 224 merge-ready records are the accepted output of the measured mining run; 536 is the complete working KB after combining community cases with other approved sources. Hashes identify which private artifacts were counted, but do not prove their contents or FTS postings integrity. The public builder now proves FTS integrity and representative MATCH coverage on the synthetic implementation. This distinction is explicit in the [evidence and reproducibility ledger](docs/evidence.md).

## Failure behavior

| Failure or risk | Control |
|---|---|
| Repeated pages or crash after a DB commit | Durable event fingerprints plus monotonic, atomic checkpoints |
| Reply arrives deeper than the normal ancestor window | Bounded retry with a terminal dead-letter state; incomplete context is not published |
| Model is temporarily unavailable | Durable bounded retry; an existing approved case remains published |
| A changed revision is incomplete, off-topic, oversized, or invalid | The revision is held or quarantined while the last approved case remains searchable |
| Model returns deterministic malformed or oversized JSON | Closed-schema validation and poison-record quarantine; processing continues |
| HTTP request or model response is oversized | Declared and actual byte ceilings apply before framework or JSON/NDJSON parsing; stream messages, records, chunks, and generated text are also bounded |
| A human reviewer explicitly rejects a new revision | Previous case is retired from FTS/API but kept for audit |
| Private DB is selected accidentally | Separate defaults plus a fail-closed synthetic guard; explicit inspection also requires loopback Host/Origin/peer and a per-launch capability token |
| Ambient proxy variables redirect model payloads | Ollama transports disable environment proxy discovery |
| A malformed model URL, redirect, or diagnostic reveals recipient details | Every sink accepts only a bare HTTP(S) origin; redirects are rejected; status exposes only a redacted endpoint label and exception class |
| User-entered or private context is sent to an unauthenticated model process | Certificate-validated HTTPS is accepted; plaintext is restricted to literal loopback plus an explicit isolated-host acknowledgement, and remote plaintext HTTP is denied |
| Ollama or embeddings are unavailable | Deterministic BM25 answer path remains operational |
| Version-specific advice is queried for another version | Version whitelist is preserved through search broadening |
| A common credential pattern or local artifact is staged | Fail-closed tracked-tree scanner and CI; history scanning remains a separate release step |

## Verification

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-dev.txt
python -m pip check
python -m pip_audit --strict --require-hashes --disable-pip --progress-spinner off -r requirements.txt -r requirements-private.txt -r requirements-dev.txt -r requirements-build.txt
python tools/build_sample_db.py
python -m pytest -q
python tools/security_scan.py
node --check web/app.js
```

Dependencies are split into four reviewed universal SHA-256 lock graphs: public runtime, optional private intake, development/CI, and the isolated build-tool profile. Runtime and development installs are wheel-only. The private profile has one explicit source-distribution exception: pinned `pyaes==1.6.1`, built without isolation or package-cache reuse only after the hash-locked, wheel-only build-tool profile has been installed. Exact install and regeneration commands are in [CONTRIBUTING.md](CONTRIBUTING.md).

CI installs and consistency-checks the wheel-only runtime and development graphs, then audits all four lockfiles together with `pip-audit --strict --require-hashes --disable-pip`. It builds the synthetic database and executes the test suite, publication scanner, and JavaScript syntax check on Python 3.11/3.12 across Ubuntu and Windows. A separate four-combination OS/Python matrix proves that the private profile installs with its pinned build backend and the sole `pyaes` exception. The scanner treats stage-0 Git index blobs as the publication source of truth, also checks differing working-tree bytes, rejects ambiguous/non-portable paths, agent configuration, unknown/binary files, and common credential literals, and accepts the two reviewed UI PNGs only at their pinned SHA-256 values. Protected release mode also requires a local, ignored organization-marker list and checks normalized pathnames as well as content. See [SECURITY.md](SECURITY.md).

## Design choices and boundaries

- **SQLite, not a platform database:** portable and sufficient for a local knowledge product; not presented as distributed production storage.
- **FTS5 first, vectors second:** every record is searchable deterministically while semantic retrieval can be measured incrementally.
- **Model-recipient boundary:** changing `OLLAMA_URL` is an explicit trust decision because that endpoint receives the question and retrieved context. Every chat, embedding, extraction, and enrichment sink canonicalizes a bare HTTP(S) origin, rejects ambient proxies and redirects, and bounds the response before parsing. Any plaintext loopback model payload requires `KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL=1` on an isolated single-user host; certificate-validated HTTPS is accepted and remote plaintext HTTP is denied. Diagnostics reveal only a generic endpoint label.
- **Human review over blind automation:** slower ingestion, safer guidance for work that can change BI metrics.
- **Explicit confidence over fluent certainty:** missing evidence remains visible.

This MVP supports migration decisions; it does **not** operate the PIX BI UI or claim unmeasured production adoption or business impact. More detail: [architecture](docs/architecture.md), [privacy and provenance](docs/privacy-and-provenance.md), and [evidence](docs/evidence.md).

## Repository map

```text
app/                       FastAPI, storage, routing, retrieval, composition
data/sample_cases.json     synthetic and redistributable demo records
.github/                   cross-platform CI and monthly dependency updates
pyproject.toml             exact direct dependency pins and profile definitions
requirements*.txt          universal SHA-256 runtime/private/dev/build lock graphs
tools/                     atomic build, validated intake, enrichment, scanner
tests/                     unit, integration, API, and security regressions
web/                       dependency-free demo UI
docs/                      architecture, evidence, privacy/provenance
CONTRIBUTING.md             synthetic-only contribution and verification rules
```

## License and trademarks

Original code in this public edition is released under the [MIT License](LICENSE). Contributions must follow the [synthetic-only contribution guide](CONTRIBUTING.md). QlikView and PIX BI are trademarks of their respective owners. This independent portfolio project is not affiliated with or endorsed by either vendor; see [TRADEMARKS.md](TRADEMARKS.md).
