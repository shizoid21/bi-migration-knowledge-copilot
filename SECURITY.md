# Security policy

## Supported version

Security fixes are applied to the current `main` branch.

## Reporting a vulnerability

Use GitHub's private security advisory flow for this repository. Do not open a public issue containing credentials, personal data, or an exploit against a real third-party system.

## Credential policy

This repository must never contain Telegram API credentials, session strings, bot tokens, private keys, populated `.env` files, `.mcp.json`, generated SQLite databases, or local-agent instruction artifacts such as `CLAUDE.md`, `AGENTS.md`, `.claude/`, and `.agents/`. The optional intake connector reads credentials from process environment or an ignored local `.env`; its database and bounded thread-replay state must remain private.

The public runtime rejects every non-synthetic database by default. Explicit private inspection additionally requires a loopback peer, literal loopback authority, matching browser origin when present, and a fresh 32+ character capability token supplied in a request header. The browser binds private requests to the validated canonical loopback origin and clears the capability and rendered private state before page exit or BFCache capture.

Raw HTTP request bodies are limited before framework parsing. Model clients cap declared and actually received response bytes before JSON/NDJSON decoding, bound stream records/chunks/generated text, disable ambient proxy discovery, and reject redirects. Every model sink accepts only a canonical bare HTTP(S) origin with no user information, path, query, or fragment. Potentially private questions, retrieved context, chat text, or database rows may be sent only to certificate-validated HTTPS or to literal plaintext loopback after the operator explicitly acknowledges that same-user processes on the host remain in the trust boundary. Public diagnostics expose only a generic endpoint label and exception class.

Run this before every public push:

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-dev.txt
python -m pip check
python -m pip_audit --strict --require-hashes --disable-pip --progress-spinner off -r requirements.txt -r requirements-private.txt -r requirements-dev.txt -r requirements-build.txt
python tools/security_scan.py
```

`pyproject.toml` records exact direct pins; all executable install paths use
separate universal dependency graphs whose transitive artifacts are protected
with SHA-256 hashes. Four lockfiles isolate runtime, private intake,
development/CI, and build-tool exposure. Runtime and development installs reject
source distributions. The sole private exception is pinned `pyaes==1.6.1`; it
must be built without isolation only after the hash-locked build profile has
installed its pinned backend from wheels:

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-build.txt
python -m pip install --no-cache-dir --only-binary=:all: --no-binary=pyaes --no-build-isolation --require-hashes -r requirements-private.txt
python -m pip check
```

Disabling the package cache forces this step to derive `pyaes` from the reviewed
source archive with the just-installed pinned backend.

Dependency updates require regenerating and reviewing all four lockfiles with
the same binary policy, then auditing all four profiles, as documented in
[CONTRIBUTING.md](CONTRIBUTING.md).

The scanner fails closed on unapproved, binary, archived, unreadable, and non-UTF-8 tracked files, common provider/generic credential literals, credential-bearing URLs, and local coding-agent configuration. Its only binary exceptions are the two reviewed UI screenshots, whose exact paths, PNG structure, dimensions, and SHA-256 values are pinned in scanner code. It scans stage-0 blobs from the current Git index as the authoritative publication snapshot without honoring Git replacement refs, rejects unmerged or non-regular entries, and also scans an existing working-tree copy when its bytes differ. Worktree reads reject symbolic-link or reparse-point ancestors. Security matching canonicalizes text and pathnames with NFKC, removes default-ignorable Unicode characters, rejects residual controls and non-portable or canonically colliding paths, and applies protected organization markers to path and content. Ignored secret files are never opened.

For the final protected publication check, create an ignored `.privacy-patterns.txt` with at least one real, non-placeholder organization marker and require it:

```bash
python tools/security_scan.py --require-private-patterns
```

This repository-local check is defense in depth. A public release must additionally use a fresh sanitized history (or a history-aware secret scan), protect changes to the workflow/scanner, inspect the exact outgoing revision, and read back the public repository after push.
