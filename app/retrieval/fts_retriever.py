"""FTS5 + cosine hybrid search для SQLite KB.

search() объединяет BM25 (FTS5) и cosine (embeddings) через RRF (k=60).
Опциональный version-фильтр оставляет только кейсы, затрагивающие нужную версию PIX BI.
"""
from __future__ import annotations
import json
import re
import sqlite3
from pathlib import Path
from typing import List, Dict, Optional


class RetrievalUnavailableError(RuntimeError):
    """The searchable index could not be queried reliably."""


def _stem(word: str) -> str:
    w = word.lower()
    for suf in ("ования", "ование", "ации", "ация", "ений", "ения",
                "ости", "ость", "ями", "ами", "ий", "ый", "ая", "ое",
                "ие", "ия", "ов", "ев", "ем", "ет", "ть", "ся"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def _title_stems(title: str) -> set:
    words = re.findall(r"[А-Яа-яЁёA-Za-z]{3,}", title)
    return {_stem(w) for w in words}


_FTS_KEYWORDS = {"AND", "OR", "NOT", "NEAR", "PHRASE"}
_MIN_COSINE_SCORE = 0.55
_MIN_COSINE_CONTRAST = 0.02
_COSINE_TOP_BAND = 0.12
_STOPWORDS = {
    "как", "что", "где", "для", "или", "при", "это", "этот", "эта", "эти",
    "нужно", "лучше", "сделать", "проверить", "подготовить", "без", "через",
    "the", "a", "an", "to", "for", "of", "in", "on", "how", "what", "with",
}
_DOMAIN_ONLY_TOKENS = {
    "pix", "bi", "qlik", "qlikview", "dashboard", "дашборд", "sql", "dwh",
    "etl", "version", "версия", "версии", "данные", "данных", "data",
}


def _tokens(value: str) -> list[str]:
    clean = re.sub(r'["\'\(\)\[\]\{\}\^\$\|\\]', ' ', value[:600], flags=re.UNICODE)
    found = re.findall(
        r'[А-Яа-яЁёA-Za-z0-9][А-Яа-яЁёA-Za-z0-9\-]*[А-Яа-яЁёA-Za-z0-9]|[А-Яа-яЁёA-Za-z0-9]{2,}',
        clean,
    )
    return [
        token.casefold()
        for token in found
        if token.upper() not in _FTS_KEYWORDS
        and token.casefold() not in _STOPWORDS
        and len(token) >= 2
    ]


def _escape_fts(query: str, boost_terms: Optional[List[str]] = None) -> str:
    """Safely build an FTS5 OR query, reserving space for routed subject terms."""
    tokens: list[str] = []
    # Router terms come first. Previously they were appended after the question
    # and silently truncated, defeating the intended subject-specific boost.
    for source in (" ".join(boost_terms or []), query):
        for token in _tokens(source):
            if token not in tokens:
                tokens.append(token)
    if not tokens:
        return ""
    return " OR ".join(f'"{token}"*' for token in tokens[:16])


def _matches_term(text: str, term: str) -> bool:
    normalized = term.casefold()
    if re.fullmatch(r"[a-z0-9][a-z0-9 _/.-]*", normalized):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])", text))
    return normalized in text


def _version_parts(value: str) -> tuple[str, tuple[int, ...]] | None:
    normalized = str(value or "").strip().casefold()
    if normalized.startswith("v") and len(normalized) > 1 and normalized[1].isdigit():
        normalized = normalized[1:]
    match = re.fullmatch(r"(.*?)(\d+(?:\.\d+)*)", normalized)
    if not match:
        return None
    prefix = match.group(1).rstrip(" -_v")
    return prefix, tuple(int(part) for part in match.group(2).split("."))


def _same_version(left: str, right: str) -> bool:
    left_parts = _version_parts(left)
    right_parts = _version_parts(right)
    if left_parts is not None and right_parts is not None and left_parts[0] == right_parts[0]:
        left_numeric, right_numeric = left_parts[1], right_parts[1]
        width = max(len(left_numeric), len(right_numeric))
        return left_numeric + (0,) * (width - len(left_numeric)) == right_numeric + (0,) * (width - len(right_numeric))
    return str(left).strip().casefold().lstrip("v") == str(right).strip().casefold().lstrip("v")


def _at_or_after(version: str, boundary: str) -> bool:
    current_parts = _version_parts(version)
    fixed_parts = _version_parts(boundary)
    if current_parts is None or fixed_parts is None or current_parts[0] != fixed_parts[0]:
        return _same_version(version, boundary)
    current, fixed = current_parts[1], fixed_parts[1]
    width = max(len(current), len(fixed))
    return current + (0,) * (width - len(current)) >= fixed + (0,) * (width - len(fixed))


def _version_ids(conn: sqlite3.Connection, version: str) -> set[str]:
    """Return version-applicable IDs using exact matches and fixed-version sunset."""
    rows = conn.execute(
        "SELECT id, affects_versions, fixed_in_version FROM cases WHERE is_published=1"
    ).fetchall()
    result = set()
    for row in rows:
        try:
            versions = json.loads(row["affects_versions"] or "[]")
            if not isinstance(versions, list) or not all(isinstance(item, str) for item in versions):
                continue
            fixed_in = str(row["fixed_in_version"] or "").strip()
            if fixed_in and _at_or_after(version, fixed_in):
                continue
            # An empty list means version-independent. A populated list is an
            # exact whitelist; substring matching made 1.3 incorrectly match 11.33.
            if not versions or any(_same_version(version, item) for item in versions):
                result.add(row["id"])
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    return result


def _cosine_search(
    conn: sqlite3.Connection,
    query_emb: bytes,
    limit: int,
    allowed_ids: Optional[set[str]] = None,
) -> list[tuple[str, float]]:
    """Compare query embedding against all cases with embeddings. Returns [(id, score)]."""
    from app.retrieval.embedder import cosine_sim
    rows = conn.execute(
        "SELECT id, embedding FROM cases "
        "WHERE is_published=1 AND embedding IS NOT NULL"
    ).fetchall()
    scored = []
    for row in rows:
        if allowed_ids is not None and row["id"] not in allowed_ids:
            continue
        score = cosine_sim(query_emb, row["embedding"])
        if score >= _MIN_COSINE_SCORE:
            scored.append((row["id"], score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]


def _calibrate_cosine(
    candidates: list[tuple[str, float]], *, has_lexical_evidence: bool
) -> list[tuple[str, float]]:
    """Abstain when cosine-only retrieval has no corpus-relative signal.

    Absolute cosine values are model-dependent. When lexical retrieval found
    nothing, a flat score distribution (including identical/broken embeddings)
    cannot distinguish a relevant record from an arbitrary nearest neighbour.
    """
    candidates = [
        (case_id, float(score))
        for case_id, score in candidates
        if float(score) >= _MIN_COSINE_SCORE
    ]
    if has_lexical_evidence or not candidates:
        return candidates
    if len(candidates) < 2:
        return []
    top = max(score for _, score in candidates)
    bottom = min(score for _, score in candidates)
    if top - bottom < _MIN_COSINE_CONTRAST:
        return []
    floor = max(_MIN_COSINE_SCORE, top - _COSINE_TOP_BAND)
    return [(case_id, score) for case_id, score in candidates if score >= floor]


def _rrf_merge(
    bm25: list[dict], cosine: list[tuple[str, float]], k: int = 60
) -> list[str]:
    """Reciprocal Rank Fusion. Returns ordered list of case IDs."""
    scores = _rrf_scores(bm25, cosine, k=k)
    return sorted(scores, key=lambda x: scores[x], reverse=True)


def _rrf_scores(
    bm25: list[dict], cosine: list[tuple[str, float]], k: int = 60
) -> dict[str, float]:
    """Return observable fused scores used to produce hybrid ranking."""
    scores: dict[str, float] = {}
    for rank, hit in enumerate(bm25):
        cid = hit["id"]
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
    for rank, (cid, _) in enumerate(cosine):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
    return scores


class FtsRetriever:
    def __init__(self, db_path: Optional[Path] = None,
                 conn: Optional[sqlite3.Connection] = None):
        self._external_conn = conn
        self._db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        if self._external_conn:
            return self._external_conn
        from app.db import get_connection, DB_PATH
        return get_connection(path=self._db_path or DB_PATH)

    def search(
        self,
        query: str,
        max_hits: int = 8,
        prefer: Optional[str] = None,
        boost_terms: Optional[List[str]] = None,
        version: Optional[str] = None,
        min_query_matches: int = 1,
        source_types: Optional[List[str]] = None,
    ) -> List[Dict]:
        if not query or not query.strip():
            return []
        fts_query = _escape_fts(query, boost_terms)
        if not fts_query:
            return []

        conn = self._conn()
        try:
            version_whitelist = _version_ids(conn, version) if version else None

            normalized_source_types = [
                value for value in dict.fromkeys(source_types or [])
                if isinstance(value, str) and value
            ]
            source_clause = ""
            source_params: list[str] = []
            if normalized_source_types:
                placeholders = ",".join("?" for _ in normalized_source_types)
                source_clause = f" AND c.source_type IN ({placeholders})"
                source_params = normalized_source_types
            source_type_whitelist = None
            if normalized_source_types:
                source_type_whitelist = {
                    row["id"]
                    for row in conn.execute(
                        f"SELECT id FROM cases WHERE is_published=1 "
                        f"AND source_type IN ({','.join('?' for _ in normalized_source_types)})",
                        normalized_source_types,
                    ).fetchall()
                }

            semantic_whitelist = version_whitelist
            if source_type_whitelist is not None:
                semantic_whitelist = (
                    source_type_whitelist
                    if semantic_whitelist is None
                    else semantic_whitelist & source_type_whitelist
                )

            bm25_limit = max_hits * 8 if version else max_hits * 4
            limit_clause = "" if version else " LIMIT ?"
            bm25_params = [fts_query, *source_params]
            if not version:
                bm25_params.append(bm25_limit)
            bm25_rows = conn.execute(
                f"""SELECT c.id, c.title, c.problem, c.solution, c.example,
                          c.qv_analog, c.version_notes, c.affects_versions,
                          c.fixed_in_version,
                          c.confidence, c.source_type, c.source_category,
                          c.source_url, c.ref, c.extra,
                          c.context_summary, c.tags,
                          (-bm25(cases_fts, 0.0, 10.0, 4.0, 5.0, 3.0, 3.0, 2.0, 5.0, 8.0)) AS bm25_score
                   FROM cases_fts
                   JOIN cases c ON c.id = cases_fts.id
                   WHERE cases_fts MATCH ? AND c.is_published=1{source_clause}
                   ORDER BY bm25_score DESC{limit_clause}""",
                bm25_params,
            ).fetchall()

            if version_whitelist is not None:
                bm25_rows = [r for r in bm25_rows if r["id"] in version_whitelist]
                bm25_rows = bm25_rows[:bm25_limit]

            query_terms = list(dict.fromkeys(_tokens(query)))
            coverage_terms = query_terms
            if min_query_matches > 1:
                coverage_terms = [
                    term for term in query_terms if term not in _DOMAIN_ONLY_TOKENS
                ]
                if len(coverage_terms) < int(min_query_matches):
                    return []
            required_query_matches = max(1, int(min_query_matches))
            bm25_hits = []
            seen_bm25 = set()
            for row in bm25_rows:
                if row["id"] in seen_bm25:
                    continue
                seen_bm25.add(row["id"])
                try:
                    extra = json.loads(row["extra"] or "{}") if row["extra"] else {}
                except Exception:
                    extra = {}
                try:
                    bm25_score = float(row["bm25_score"] or 0)
                except Exception:
                    bm25_score = 0.0
                searchable = " ".join(
                    str(row[field] or "")
                    for field in ("title", "problem", "solution", "context_summary", "tags")
                ).casefold()
                matched_terms = [
                    term for term in (boost_terms or []) if _matches_term(searchable, term)
                ]
                entity_matches = len(set(matched_terms))
                query_matches = sum(_matches_term(searchable, term) for term in coverage_terms)
                if boost_terms and entity_matches == 0:
                    continue
                lexical_evidence = (
                    query_matches
                    if required_query_matches > 1
                    else max(query_matches, entity_matches)
                )
                if lexical_evidence < required_query_matches:
                    continue
                bm25_hits.append({
                    "id": row["id"],
                    "title": row["title"],
                    "confidence": row["confidence"] or "likely",
                    "score": entity_matches + bm25_score,
                    "match_reason": [
                        f"entity terms={entity_matches}",
                        f"weighted BM25={bm25_score:.2f}",
                    ],
                    "source_type": row["source_type"] or "community_case",
                    "source_category": row["source_category"],
                    "ref": row["ref"] or row["source_url"] or "",
                    "context_summary": row["context_summary"] or "",
                    "_relevance": entity_matches + bm25_score,
                    "_entity_matches": entity_matches,
                    "_query_matches": query_matches,
                    "_item": {
                        "extra": extra,
                        "_title_stems": _title_stems(row["title"] or ""),
                        "problem": row["problem"] or "",
                        "solution": row["solution"] or "",
                        "example": row["example"] or "",
                        "qv_analog": row["qv_analog"] or "",
                        "version_notes": row["version_notes"] or "",
                        "affects_versions": row["affects_versions"] or "[]",
                        "fixed_in_version": row["fixed_in_version"],
                    },
                })

            bm25_hits.sort(
                key=lambda hit: (hit["_entity_matches"], hit["score"]), reverse=True
            )

            cosine_hits: list[tuple[str, float]] = []
            has_embeddings = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM cases "
                "WHERE is_published=1 AND embedding IS NOT NULL LIMIT 1)"
            ).fetchone()[0]
            if has_embeddings:
                try:
                    from app.retrieval.embedder import embed
                    query_emb = embed(query)
                    if query_emb:
                        raw_cosine = _cosine_search(
                            conn,
                            query_emb,
                            limit=max_hits * 4,
                            allowed_ids=semantic_whitelist,
                        )
                        cosine_hits = _calibrate_cosine(
                            raw_cosine,
                            has_lexical_evidence=bool(bm25_hits),
                        )
                except sqlite3.OperationalError:
                    raise
                except Exception:
                    pass

            rrf_scores: dict[str, float] = {}
            if cosine_hits:
                rrf_scores = _rrf_scores(bm25_hits, cosine_hits)
                merged_ids = sorted(rrf_scores, key=rrf_scores.get, reverse=True)
            else:
                merged_ids = [h["id"] for h in bm25_hits]

            id_to_hit = {h["id"]: h for h in bm25_hits}
            for cid, score in cosine_hits:
                if cid not in id_to_hit:
                    try:
                        row = conn.execute(
                            "SELECT id, title, problem, solution, example, qv_analog, version_notes, "
                            "affects_versions, fixed_in_version, confidence, source_type, source_category, "
                            "source_url, ref, extra, context_summary "
                            "FROM cases WHERE id=? AND is_published=1", (cid,)
                        ).fetchone()
                        if row:
                            try:
                                extra = json.loads(row["extra"] or "{}") if row["extra"] else {}
                            except Exception:
                                extra = {}
                            searchable = " ".join(
                                str(row[field] or "")
                                for field in ("title", "problem", "solution", "context_summary")
                            ).casefold()
                            cosine_entity_matches = len({
                                term for term in (boost_terms or [])
                                if _matches_term(searchable, term)
                            })
                            if boost_terms and cosine_entity_matches == 0:
                                continue
                            cosine_query_matches = sum(
                                _matches_term(searchable, term) for term in coverage_terms
                            )
                            cosine_evidence = (
                                cosine_query_matches
                                if required_query_matches > 1
                                else max(cosine_query_matches, cosine_entity_matches)
                            )
                            if cosine_evidence < required_query_matches:
                                continue
                            id_to_hit[cid] = {
                                "id": row["id"],
                                "title": row["title"],
                                "confidence": row["confidence"] or "likely",
                                "score": score,
                                "match_reason": [f"cosine (score={score:.3f})"],
                                "source_type": row["source_type"] or "community_case",
                                "source_category": row["source_category"],
                                "ref": row["ref"] or row["source_url"] or "",
                                "context_summary": row["context_summary"] or "",
                                "_relevance": cosine_entity_matches + score,
                                "_entity_matches": cosine_entity_matches,
                                "_query_matches": cosine_query_matches,
                                "_item": {
                                    "extra": extra,
                                    "_title_stems": _title_stems(row["title"] or ""),
                                    "problem": row["problem"] or "",
                                    "solution": row["solution"] or "",
                                    "example": row["example"] or "",
                                    "qv_analog": row["qv_analog"] or "",
                                    "version_notes": row["version_notes"] or "",
                                    "affects_versions": row["affects_versions"] or "[]",
                                    "fixed_in_version": row["fixed_in_version"],
                                },
                            }
                    except sqlite3.OperationalError:
                        raise
                    except Exception:
                        pass

            hits = []
            seen = set()
            for cid in merged_ids:
                if cid in seen or cid not in id_to_hit:
                    continue
                seen.add(cid)
                hit = id_to_hit[cid]
                if rrf_scores:
                    cosine_by_id = dict(cosine_hits)
                    hit["score"] = rrf_scores[cid]
                    hit["match_reason"] = list(hit.get("match_reason", [])) + [
                        f"cosine={cosine_by_id[cid]:.3f}"
                        if cid in cosine_by_id else "cosine=not-in-top-set",
                        f"RRF(k=60)={rrf_scores[cid]:.6f}",
                    ]

                related_rows = conn.execute(
                    "SELECT cs.related_id FROM case_similarities cs "
                    "JOIN cases related ON related.id=cs.related_id "
                    "WHERE cs.case_id=? AND related.is_published=1 "
                    "ORDER BY cs.score DESC LIMIT 3",
                    (cid,),
                ).fetchall()
                hit["related"] = [r["related_id"] for r in related_rows]

                based_on = hit.get("_item", {}).get("extra", {}).get("based_on_cases", [])
                safe_ids = (
                    [value for value in based_on[:3] if isinstance(value, str)]
                    if isinstance(based_on, list)
                    else []
                )
                hit["_based_sources"] = []
                for based_id in safe_ids:
                    based = conn.execute(
                        "SELECT id, title, confidence, source_type, source_category, "
                        "ref, source_url FROM cases WHERE id=? AND is_published=1",
                        (based_id,),
                    ).fetchone()
                    if based:
                        hit["_based_sources"].append({
                            "id": based["id"],
                            "title": based["title"],
                            "confidence": based["confidence"] or "likely",
                            "source_type": based["source_type"] or "community_case",
                            "source_category": based["source_category"],
                            "ref": based["ref"] or based["source_url"] or "",
                        })

                hits.append(hit)
                if len(hits) >= max_hits * 2:
                    break

            if prefer and hits:
                preferred_types = {
                    "docs": {"pixbi_documentation", "project_guidance"},
                    "guidance": {"pixbi_documentation", "project_guidance"},
                    "recipes": {"community_recipe", "synthetic_recipe"},
                    "cases": {"community_case", "synthetic_case"},
                }.get(prefer, {prefer})
                preferred = [h for h in hits if h["source_type"] in preferred_types]
                if preferred:
                    top_relevance = max(float(h.get("_relevance", 0)) for h in hits)
                    best_preferred = max(
                        preferred, key=lambda h: float(h.get("_relevance", 0))
                    )
                    if top_relevance <= 0 or float(best_preferred.get("_relevance", 0)) >= top_relevance * 0.8:
                        hits = [best_preferred] + [h for h in hits if h["id"] != best_preferred["id"]]

        except sqlite3.OperationalError as exc:
            raise RetrievalUnavailableError(
                "The local knowledge index is unavailable or inconsistent."
            ) from exc
        finally:
            if not self._external_conn:
                conn.close()

        return hits[:max_hits]

    def source_overview(self) -> List[Dict]:
        """Return one representative published row for every knowledge layer."""
        conn = self._conn()
        try:
            rows = conn.execute(
                """SELECT id, title, problem, solution, example, qv_analog,
                          version_notes, affects_versions, fixed_in_version,
                          confidence, source_type, source_category,
                          source_url, ref, extra, context_summary
                   FROM cases WHERE is_published=1
                   ORDER BY source_type, id"""
            ).fetchall()
            by_type: dict[str, Dict] = {}
            for row in rows:
                if row["source_type"] in by_type:
                    continue
                try:
                    extra = json.loads(row["extra"] or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    extra = {}
                by_type[row["source_type"]] = {
                    "id": row["id"],
                    "title": row["title"],
                    "confidence": row["confidence"] or "likely",
                    "score": 1.0,
                    "match_reason": ["knowledge-layer inventory"],
                    "source_type": row["source_type"] or "community_case",
                    "source_category": row["source_category"],
                    "ref": row["ref"] or row["source_url"] or "",
                    "context_summary": row["context_summary"] or "",
                    "related": [],
                    "_relevance": 1.0,
                    "_entity_matches": 0,
                    "_query_matches": 0,
                    "_based_sources": [],
                    "_item": {
                        "extra": extra,
                        "_title_stems": _title_stems(row["title"] or ""),
                        "problem": row["problem"] or "",
                        "solution": row["solution"] or "",
                        "example": row["example"] or "",
                        "qv_analog": row["qv_analog"] or "",
                        "version_notes": row["version_notes"] or "",
                        "affects_versions": row["affects_versions"] or "[]",
                        "fixed_in_version": row["fixed_in_version"],
                    },
                }
            return list(by_type.values())
        except sqlite3.OperationalError as exc:
            raise RetrievalUnavailableError(
                "The local knowledge index is unavailable or inconsistent."
            ) from exc
        finally:
            if not self._external_conn:
                conn.close()
