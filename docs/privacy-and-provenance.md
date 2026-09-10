# Privacy and provenance

## Data classes

| Class | Example | Public-repository policy |
|---|---|---|
| Credentials | API hash, session string, token, private key | never store, echo, or publish |
| Personal data | display name, sender ID, direct message URL | exclude or irreversibly replace |
| Client context | company, project code, internal schema or measure | exclude; retain only generic engineering context |
| Third-party content | manuals, installers, full chat exports | do not redistribute without an explicit grant |
| Derived knowledge | concise reviewed case written in original words | publish only after provenance/legal/privacy review |
| Synthetic fixture | invented schema, metric, and message | safe default for the public demo |

The public runtime and private intake use different default databases: `demo_kb.db` and `intake_kb.db`. Both are ignored, but only the demo can be reconstructed from tracked synthetic JSON. The API additionally rejects a database unless every row satisfies the complete synthetic marker contract.

## Private replay state

The optional intake keeps only the bounded snapshot needed to reconstruct a thread split across pages: normalized text, timestamp, source ordinal, and pseudonymous message key. New checkpoints are namespaced by the target database and use hashes derived from Telegram's immutable peer identity; raw aliases are not written. The database, retry queue, checkpoint JSON, console, and any direct source provenance remain private operator state.

Run private intake in a local directory accessible only to the operator's OS account and outside cloud-sync/shared folders. On POSIX, use an owner-only umask such as `077`; on Windows, verify that inherited ACLs do not grant other local users access. The implementation assumes exactly one intake writer per database/state pair. SQLite transactions and the checkpoint file lock protect documented local transitions, but this portfolio build does not claim encrypted-at-rest storage, hostile same-user isolation, or multi-writer orchestration.

An observed revision that is off-topic, incomplete, oversized, deterministically invalid, or otherwise quarantined updates the latest disposition but preserves the last approved case in FTS/API. A transient infrastructure failure also preserves that case and enters bounded retry. Only an explicit human reviewer rejection sets the prior case's `is_published` flag to false; the publication-state change and rejection disposition commit together. A later approved revision can reuse and republish the stable case ID. The event row is a latest-state operational ledger, not immutable audit history.

## Provenance contract

A private working record may carry a local source reference, confidence, extraction time, version scope, and review state. A public export must transform it: remove personal identifiers and direct message IDs, retain only the minimum evidence category, rewrite the case in original words, and assign a synthetic public reference.

An accessible source is not automatically redistributable. Artifact hashes in `docs/evidence.md` attest which private files were counted; they neither reveal their contents nor make private metrics independently reproducible.

## Secret and local-state handling

- Credentials are resolved from process environment or an ignored local `.env`; error and status output names variables but never prints their values.
- Direct Telegram URL/ID provenance is disabled unless the operator passes `--include-source-provenance` for a private KB.
- Dry-run and automatic modes report counts and pseudonymous event prefixes rather than raw chat aliases or message text.
- Any model payload, including a synthetic-demo question that may contain user-entered private text, is released only to certificate-validated HTTPS or to a literal plaintext loopback origin after `KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL=1`. That acknowledgement is suitable only for an isolated, single-user host; loopback location alone does not authenticate the model process against another process running as the same user.
- Database files, WAL/SHM/journal variants, build temporaries, intake state, sessions, populated environment files, MCP configuration, archives, backups, and local-agent artifacts are ignored and forbidden from the public tree.
- If a real credential ever entered Git history, removing the file is insufficient: rotate the credential and rewrite or abandon that history.

## Publication scanner boundary

`tools/security_scan.py` treats stage-0 blobs from the current Git index as the authoritative publication snapshot, disables Git replacement refs while reading them, and also scans an existing working-tree copy when its bytes differ. It rejects unmerged and non-regular Git entries, symbolic-link/reparse worktree ancestry, unknown extensions, binaries, invalid UTF-8, unreadable files, local coding-agent configuration, database variants, common provider/generic credential literals, credential-bearing URLs, and organization-specific markers. Matching canonicalizes text and pathnames with NFKC, removes default-ignorable Unicode characters, rejects residual controls and non-portable or canonically colliding paths, so alternate separators or zero-width characters cannot hide a credential or private marker. Output contains only a safe path label, snapshot label, and category—never the matched value.

The two UI screenshots are the only approved binaries. Their paths, PNG structure, dimensions, and SHA-256 values are pinned in scanner code; changing either file requires an explicit reviewed hash update. For a protected release, `--require-private-patterns` also requires an ignored `.privacy-patterns.txt` list containing at least one non-placeholder organization marker, applied to normalized pathnames and content.

Current-tree scanning does not prove that an old Git history is clean. This project therefore starts with a fresh public root history; a history-aware secret scan and post-publication readback remain separate release checks.

## Publication workflow

1. Start from an explicit allow-list of public code, documentation, synthetic data, and the reviewed screenshot.
2. Populate the ignored `.privacy-patterns.txt` from the example and run the protected scanner mode.
3. Build `demo_kb.db` from `data/sample_cases.json`; run tests, dependency checks, and JavaScript syntax validation.
4. Inspect `git ls-files`, the staged diff, executable bits, and the exact commit that will be published.
5. Use a fresh root history; never copy the private repository's `.git` directory.
6. Run a history-aware credential scan on that commit.
7. Confirm the destination repository/account and visibility immediately before the external write.
8. Read the public repository back and re-run the scanner/test instructions from a clean clone.

The human publisher owns the final decision. The public repository intentionally does not automate publication of private records.
