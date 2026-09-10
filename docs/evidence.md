# Evidence and reproducibility ledger

This page separates two kinds of evidence that must not be mixed:

1. **Public and reproducible** — checks anyone can run from this repository using synthetic data.
2. **Private-snapshot attestation** — counts rechecked during sanitization against withheld working artifacts that contain source references and therefore cannot be published.

## Public demo checks

Run from a fresh clone with Python 3.11 or 3.12:

```bash
python -m venv .venv
# activate the environment
python -m pip install --only-binary=:all: --require-hashes -r requirements-dev.txt
python -m pip check
python -m pip_audit --strict --require-hashes --disable-pip --progress-spinner off -r requirements.txt -r requirements-private.txt -r requirements-dev.txt -r requirements-build.txt
python tools/build_sample_db.py
python -m pytest -q
python tools/security_scan.py
node --check web/app.js
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The strict dependency-review command above audits every lock graph, not only the
graph installed by the preceding test-environment command.

Private-profile installation is checked in a separate clean environment so its
build tools do not become an undeclared public-runtime dependency:

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-build.txt
python -m pip install --no-cache-dir --only-binary=:all: --no-binary=pyaes --no-build-isolation --require-hashes -r requirements-private.txt
python -m pip check
```

The four files are universal, exactly pinned, and SHA-256 hash-locked. Runtime,
development, and build-tool installs are wheel-only. Pinned `pyaes==1.6.1` is
the sole private source-distribution exception; its build runs without isolation
or package-cache reuse against the already installed, pinned build-tool graph.

Expected invariant checks:

- the synthetic build loads 12 canonical rows, passes the FTS5 integrity check, and proves representative `MATCH` coverage for every published record;
- the complete public suite passes from a fresh checkout; the 2026-09-11 Windows verification collected 821 tests: 819 passed and 2 POSIX-filesystem checks skipped;
- clean development and cache-disabled private environments installed on Python 3.12.10 from the four exact, reviewed lockfiles; on 2026-09-11, both `pip check` runs reported no broken requirements and the combined four-lock `pip-audit` reported no known vulnerabilities;
- CI is configured to install and consistency-check the runtime and development wheel graphs with artifact-hash enforcement, audit the pinned versions in all four lockfiles together in strict hash-required mode without invoking pip's resolver, and install the private profile through its controlled `pyaes` build path on Ubuntu/Windows with Python 3.11/3.12;
- `/api/health`, `/api/kb/meta`, `/api/search`, and `/api/ask` return HTTP 200;
- `/api/ask_llm` falls back to the deterministic answer when Ollama is unavailable;
- oversized declared or streamed HTTP/model payloads fail before framework or JSON/NDJSON parsing, and private model payloads fail closed unless their recipient meets the documented trust policy;
- the publication scanner rejects secrets in staged Git blobs even when working-tree bytes differ, replacement-ref substitution, unsafe worktree ancestry, private markers in normalized paths or content, local-agent configuration, canonical path collisions, SQLite files, unknown binaries, Unicode/control-obfuscated matches, and modified screenshot hashes;
- the test count in the README must match the latest verified run and CI result.

## Synthetic end-to-end example

Input:

```text
Как проверить JOIN fan-out и grain витрины?
```

Expected trace:

```text
QueryRouter intent: howto
Retrieval: FTS5/BM25 (embeddings optional)
Relevant source: DEMO-CASE-005 — JOIN fan-out: контроль grain до объединения
Answer contract: source + confidence + risks + QA checklist
```

This example demonstrates the contract and fallback behavior; it does not claim retrieval quality for a production corpus.

## Private working snapshot

The following counts were rechecked locally on 2026-09-04. Raw artifacts are withheld because they contain direct message references and working-project context. SHA-256 identifies the exact reviewed artifacts without publishing their contents.

| Withheld artifact | SHA-256 | Check |
|---|---|---|
| mining manifest | `7D94B872C297917B472703A01A7FEE16A88F91955B9998498075E36B18D3A99F` | `scanned_messages=16,504`; `raw_positions=263` |
| merge-ready records | `725ED165AAB2616148BEC0193B99BB192E669441CE081187D8A7155AAB98BF17` | 224 records |
| duplicate-drop records | `168D47255291B02ED840A28636BCCC0E1B289487B055FF9E1A63D9BE0EA1F5B6` | 23 records |
| privacy/legal hold records | `2DDD3322E8F185E610A9685E88AA31BEEF9003ACE046FAA91692C7EF6D43E1D8` | 16 records |
| SQLite knowledge base | `D6DE1DE83C9BCDD39F3B98EBAE4F8CC1BA41071B2EF030C6836CEF69A300DE3A` | 536 canonical rows; historical external-content FTS count 536 |

Cross-checks:

```text
224 merge-ready + 23 duplicate-drop + 16 hold = 263 candidates
434 community cases + 75 documentation sections + 27 recipes = 536 records
19 records with embeddings
109 materialized similarity links
```

These hashes identify which private artifacts were counted; they do not make the private source corpus independently reproducible, prove the contents, or by themselves prove FTS posting-list integrity. The stronger integrity and `MATCH` coverage assertions are made only for the runnable public synthetic build. No production-impact claim is made.

---

## Кратко по-русски

Публичные проверки выше воспроизводятся на синтетических данных. Метрики рабочего проекта самостоятельно подтверждены по конкретным приватным артефактам, их SHA-256 приведены в таблице, но сами файлы не публикуются из-за прямых ссылок на сообщения и рабочего контекста. Поэтому числа являются аттестацией закрытого снимка, а не результатом, который можно заново получить из GitHub-репозитория; целостность posting lists доказана только для публичной синтетической сборки.
