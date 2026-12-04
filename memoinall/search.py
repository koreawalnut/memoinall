"""하이브리드 검색: 벡터 유사도 + n-gram FTS 를 RRF 로 융합.

둘 중 하나만 쓰면 반드시 새는 구멍이 있다.
- 벡터만: "그때 그 결제 모듈 이슈" 같은 애매한 질의는 잘 찾지만, 정확한 고유명사에 약하다.
- FTS만: 고유명사는 정확하지만 "비슷한 얘기"를 못 찾는다.
RRF(Reciprocal Rank Fusion)는 점수 스케일이 다른 두 랭킹을 정규화 없이 합칠 수 있다.
"""

from __future__ import annotations

import numpy as np

from . import config, db, embed, store, textutil


def _vector_scores(query: str):
    matrix, meta = store.vector_index()
    if matrix.shape[0] == 0:
        return np.empty(0), meta
    qvec, _ = embed.encode([query], is_query=True)
    return matrix @ qvec[0], meta


def _vector_hits(scores, k: int, scope=None) -> list[tuple[int, float, str]]:
    sims, meta = scores
    if not len(sims):
        return []
    if scope is not None:
        where, params = scope
        allowed = {row["id"] for row in db.query(f"SELECT m.id FROM memos m WHERE {where}", params)}
        indices = [i for i, (_, memo_id, _) in enumerate(meta) if memo_id in allowed]
        if not indices:
            return []
        sims = sims[indices]
        meta = [meta[i] for i in indices]
    k = min(k, sims.shape[0])
    idx = np.argpartition(-sims, k - 1)[:k]
    idx = idx[np.argsort(-sims[idx])]
    return [(meta[i][1], float(sims[i]), meta[i][2]) for i in idx]


def _match(expr: str, k: int, scope) -> list[int]:
    if not expr:
        return []
    where, params = scope
    try:
        rows = db.query(
            "SELECT memo_fts.rowid, bm25(memo_fts, 1.0, 0.5) AS score FROM memo_fts "
            "JOIN memos m ON m.id=memo_fts.rowid "
            f"WHERE memo_fts MATCH ? AND {where} ORDER BY score LIMIT ?",
            (expr, *params, k),
        )
    except Exception:
        return []  # 구문 오류나는 질의는 벡터 쪽에 맡긴다
    return [int(r["rowid"]) for r in rows]


def _fts_hits(query: str, k: int, scope) -> list[int]:
    """AND 로 먼저 찾고, 빈약하면 OR 로 넓힌다.

    AND 결과를 앞에 두는 게 핵심이다. 전부 포함한 메모가 부분 일치보다
    항상 위에 오도록 순서로 우선순위를 표현한다(RRF 는 순위만 본다).
    """
    strict = _match(textutil.ngram_query(query, "AND"), k, scope)
    if len(strict) >= max(3, k // 10):
        return strict
    loose = _match(textutil.ngram_query(query, "OR"), k, scope)
    seen = set(strict)
    return strict + [mid for mid in loose if mid not in seen]


def _rrf(rankings: list[list[int]], weights: list[float]) -> dict[int, float]:
    scores: dict[int, float] = {}
    for ranking, weight in zip(rankings, weights):
        for rank, memo_id in enumerate(ranking):
            scores[memo_id] = scores.get(memo_id, 0.0) + weight / (config.RRF_K + rank + 1)
    return scores


def search(
    query: str,
    *,
    limit: int = 20,
    tag: str | None = None,
    tags: list[str] | None = None,
    person: str | None = None,
    since: str | None = None,
    until: str | None = None,
    pool: int = 120,
    ids_only: bool = False,
    offset: int = 0,
    vector_scores=None,
) -> list[dict]:
    query = (query or "").strip()
    if not query:
        memos = store.list_memos(limit=limit, offset=offset, tag=tag, tags=tags, person=person, since=since, until=until, ids_only=ids_only)
        if ids_only:
            return memos
        for m in memos:
            m["score"] = 0.0
            m["snippet"] = textutil.snippet(m["body"], "")
            m["why"] = "최근순"
        return memos

    filters = dict(tag=tag, tags=tags, person=person, since=since, until=until)
    scope = store.memo_filter_sql(**filters)
    scores = vector_scores if vector_scores is not None else _vector_scores(query)
    # 재사용하는 점수에는 앞 페이지를 읽은 뒤 보관되거나 삭제된 메모가 남을 수 있다.
    vec = _vector_hits(scores, pool, scope if any(filters.values()) or vector_scores is not None else None)
    fts = _fts_hits(query, pool, scope)

    # 같은 메모의 청크가 여러 번 뜨면 가장 좋은 것만 남긴다
    best_chunk: dict[int, tuple[float, str]] = {}
    vec_order: list[int] = []
    for memo_id, sim, text in vec:
        if memo_id not in best_chunk:
            best_chunk[memo_id] = (sim, text)
            vec_order.append(memo_id)

    fused = _rrf([vec_order, fts], [1.0, 0.8])
    if not fused:
        return []

    ranked = sorted(fused.items(), key=lambda kv: -kv[1])

    results: list[dict] = []
    vec_set, fts_set = set(vec_order), set(fts)
    for memo_id, score in ranked:
        if offset:
            offset -= 1
            continue
        if ids_only:
            results.append({"id": memo_id})
            if len(results) >= limit:
                break
            continue
        try:
            memo = store.get_memo(memo_id)
        except KeyError:
            continue
        if memo["archived"]:
            continue
        sim, chunk_text = best_chunk.get(memo_id, (0.0, ""))
        memo["score"] = round(score, 6)
        memo["similarity"] = round(sim, 4)
        memo["matched_chunk"] = chunk_text
        memo["snippet"] = textutil.snippet(chunk_text or memo["body"], query)
        memo["why"] = _why(memo_id in vec_set, memo_id in fts_set)
        results.append(memo)
        if len(results) >= limit:
            break
    return results


def feed_page(query: str, offset: int, limit: int, **filters) -> list[dict]:
    return search(query, limit=limit + 1, offset=offset, pool=max(120, offset + limit + 1), **filters)


def feed_result_ids(query: str, **filters) -> list[int]:
    """Follow the same ranked 40-item pages as the feed, encoding the query only once."""
    if query.strip():
        ids = {}
        scores = _vector_scores(query.strip())
        offset = 0
        while len(ids) <= 1000:
            rows = feed_page(query, offset, 40, ids_only=True, vector_scores=scores, **filters)
            ids.update(dict.fromkeys(row["id"] for row in rows[:40]))
            if len(rows) <= 40:
                break
            offset += 40
        result = list(ids)
    else:
        result = [row["id"] for row in store.list_memos(limit=1001, ids_only=True, **filters)]
    if len(result) > 1000:
        raise ValueError("한 번에 1,000건까지 사용할 수 있습니다. 조건을 좁히거나 메모를 직접 선택하세요.")
    return result


def _why(by_vector: bool, by_keyword: bool) -> str:
    if by_vector and by_keyword:
        return "의미+키워드"
    if by_vector:
        return "의미"
    return "키워드"


def similar(memo_id: int, limit: int = 8) -> list[dict]:
    """이 메모와 비슷한 다른 메모. '전에 비슷한 생각 했었는데' 를 잡아준다."""
    row = db.one("SELECT body FROM memos WHERE id=?", (memo_id,))
    if not row:
        return []
    hits = search(row["body"][:800], limit=limit + 1)
    return [h for h in hits if h["id"] != memo_id][:limit]
