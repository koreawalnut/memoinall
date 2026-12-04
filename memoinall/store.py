"""메모 저장 · 파생물 생성 파이프라인.

원문 저장은 동기(즉시 성공), 임베딩/추출은 비동기 큐로 돌린다.
적는 사람이 파이프라인을 기다리게 만들면 안 되기 때문이다.
"""

from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime

from . import config, db, embed, extract, settings, textutil, todos
from .source_tags import IMPORT_SOURCES, SOURCE_TAGS, append_source_tag

log = logging.getLogger(__name__)

_jobs: "queue.Queue[int | None]" = queue.Queue()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def _parse(ts: str) -> datetime:
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return datetime.now()


# --------------------------------------------------------------------------- 쓰기


def add_memo(
    body: str,
    source: str = "web",
    *,
    created_at: str | None = None,
    updated_at: str | None = None,
    external_id: str | None = None,
    enqueue_enrich: bool = True,
    clear_draft: str | None = None,
) -> dict:
    """메모 저장.

    created_at/external_id 는 임포트용이다. 외부 앱에서 가져온 메모는 원본 작성
    시각을 유지해야 시간 기반 검색·롤업이 의미를 갖는다.
    """
    body = (body or "").strip()
    if not body:
        raise ValueError("빈 메모는 저장할 수 없습니다.")
    original = body
    body = append_source_tag(body, source)
    created = created_at or now_iso()
    conn = db.connect()
    with conn:
        cur = conn.execute(
            "INSERT INTO memos(body, title, created_at, updated_at, source, external_id) VALUES(?,?,?,?,?,?)",
            (body, textutil.title_from(body), created, updated_at or created, source, external_id),
        )
        memo_id = int(cur.lastrowid)
        _index_body(conn, memo_id, body)
        if clear_draft:
            conn.execute("DELETE FROM meta WHERE key=?", (clear_draft,))
        if body != original:
            _remember_import_alias(conn, memo_id, created, original, created, body)
    if enqueue_enrich:
        enqueue(memo_id)
    return get_memo(memo_id)


def find_by_external(source: str, external_id: str) -> int | None:
    row = db.one(
        "SELECT id FROM memos WHERE source=? AND external_id=?", (source, external_id)
    )
    return int(row["id"]) if row else None


class MemoEditConflict(ValueError):
    """The saved body changed since the editor opened it."""


def update_memo(memo_id: int, body: str, *, expected_body: str | None = None, enqueue_enrich: bool = True) -> dict:
    body = (body or "").strip()
    if not body:
        raise ValueError("빈 메모는 저장할 수 없습니다.")
    # 태그 필터는 저장 직후에도 맞아야 한다. 원문·FTS·태그를 함께 반영하고,
    # 시간이 걸리는 임베딩과 나머지 추출만 뒤의 보강 작업에 맡긴다.
    conn = db.connect()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT body FROM memos WHERE id=?", (memo_id,)).fetchone()
        if current is None:
            raise KeyError(f"메모 {memo_id} 없음")
        if expected_body is not None and current["body"] != expected_body:
            if current["body"] == body:
                return get_memo(memo_id)
            raise MemoEditConflict("다른 창에서 이 메모를 수정했습니다.")
        if current["body"] == body:
            return get_memo(memo_id)
        conn.execute(
            "UPDATE memos SET body=?, title=?, updated_at=?, enriched_at=NULL WHERE id=?",
            (body, textutil.title_from(body), now_iso(), memo_id),
        )
        _index_body(conn, memo_id, body)
        saved = get_memo(memo_id)
    if enqueue_enrich:
        enqueue(memo_id)
    return saved


def delete_memo(memo_id: int) -> None:
    db.execute("DELETE FROM memo_fts WHERE rowid=?", (memo_id,))
    db.execute("DELETE FROM memos WHERE id=?", (memo_id,))
    _search_cache.invalidate()


def content_uids() -> dict[str, int]:
    """내용 기준 식별자 → 메모 id.

    받은 파일을 넣을 때 '이미 같은 내용을 갖고 있는가'를 판단하려고. 소스가
    달라도(내가 직접 쓴 메모가 남을 거쳐 돌아온 경우) 중복으로 잡아야 해서
    external_id 로는 부족하다.
    """
    from . import exchange  # 순환 방지 — exchange 는 store 를 쓴다

    by_id = {
        int(r["id"]): exchange.content_uid(r["created_at"], r["body"])
        for r in db.query("SELECT id, created_at, body FROM memos")
    }
    current = {uid: memo_id for memo_id, uid in by_id.items()}
    aliases = {
        r["original_uid"]: int(r["memo_id"])
        for r in db.query("SELECT * FROM memo_import_aliases")
        if by_id.get(r["memo_id"]) == r["tagged_uid"]
    }
    return {**aliases, **current}


def _index_body(conn, memo_id: int, body: str) -> None:
    """원문을 바꾸는 트랜잭션 안에서 검색과 태그도 즉시 반영한다."""
    conn.execute("UPDATE memos SET todo_version=0 WHERE id=?", (memo_id,))
    conn.execute("DELETE FROM memo_fts WHERE rowid=?", (memo_id,))
    conn.execute("INSERT INTO memo_fts(rowid, grams, raw) VALUES(?,?,?)",
                 (memo_id, textutil.ngram_index_text(body), textutil.normalize(body).lower()))
    conn.execute("DELETE FROM facets WHERE memo_id=? AND kind='tag'", (memo_id,))
    source = conn.execute("SELECT source FROM memos WHERE id=?", (memo_id,)).fetchone()["source"]
    conn.executemany("INSERT OR IGNORE INTO facets(memo_id,kind,value) VALUES(?,'tag',?)",
                     [(memo_id, tag) for tag in extract.tag_names(body, imported=source in IMPORT_SOURCES)])


def _remember_import_alias(conn, memo_id, old_created, old_body, created, body) -> None:
    from .exchange import content_uid

    old_uid, uid = content_uid(old_created, old_body), content_uid(created, body)
    if old_uid == uid:
        return
    conn.execute("UPDATE memo_import_aliases SET tagged_uid=? WHERE memo_id=? AND tagged_uid=?",
                 (uid, memo_id, old_uid))
    conn.execute("INSERT OR REPLACE INTO memo_import_aliases VALUES(?,?,?)", (memo_id, old_uid, uid))


def remember_import_body(memo_id: int, original: str) -> None:
    conn = db.connect()
    with conn:
        row = conn.execute("SELECT created_at,body FROM memos WHERE id=?", (memo_id,)).fetchone()
        if row:
            _remember_import_alias(conn, memo_id, row["created_at"], original, row["created_at"], row["body"])


def backfill_source_tags() -> int:
    """첫 화면이 열린 뒤 한 번만 보완한다. 작성·수정 시각은 유지한다."""
    conn, count = db.connect(), 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM meta WHERE key='source_tags_v1'").fetchone():
            return 0
        marks = ",".join("?" for _ in SOURCE_TAGS)
        rows = conn.execute(f"SELECT id,body,source,created_at FROM memos WHERE source IN ({marks})",
                            tuple(SOURCE_TAGS)).fetchall()
        for row in rows:
            body = append_source_tag(row["body"], row["source"])
            if body == row["body"]:
                continue
            conn.execute("UPDATE memos SET body=?,enriched_at=NULL WHERE id=?", (body, row["id"]))
            _index_body(conn, row["id"], body)
            _remember_import_alias(conn, row["id"], row["created_at"], row["body"], row["created_at"], body)
            count += 1
        conn.execute("INSERT INTO meta(key,value) VALUES('source_tags_v1','done')")
    if count:
        invalidate_cache()
    return count


def correct_import_times(memo_id: int, changes: dict, *, dry_run: bool, enqueue_enrich: bool) -> bool:
    """원본을 재확인한 시각만 보정한다. 사용자가 수정한 시각은 그대로 둔다."""
    changes = {key: (old, new) for key, (old, new) in changes.items()
               if key in ("created_at", "updated_at") and old and new and old != new}
    if not changes:
        return False
    conn = db.connect()
    with conn:
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM memos WHERE id=?", (memo_id,)).fetchone()
        if not row:
            return False
        updates = {key: new for key, (old, new) in changes.items() if row[key] == old}
        if not updates:
            return False
        if dry_run:
            return True
        fields = ",".join(f"{key}=?" for key in updates)
        conn.execute(f"UPDATE memos SET {fields},enriched_at=NULL,todo_version=0 WHERE id=?", (*updates.values(), memo_id))
        _remember_import_alias(conn, memo_id, row["created_at"], row["body"],
                               updates.get("created_at", row["created_at"]), row["body"])
    if enqueue_enrich:
        enqueue(memo_id)
    return True


def count_by_source(source: str) -> dict:
    """한 소스에서 가져온 메모의 건수와 기간. '무엇을 지우게 되는지' 보여주려고."""
    row = db.one(
        "SELECT COUNT(*) n, MIN(created_at) first, MAX(created_at) last, "
        "SUM(CASE WHEN archived=1 THEN 1 ELSE 0 END) archived FROM memos WHERE source=?",
        (source,),
    )
    n = int(row["n"]) if row else 0
    return {
        "source": source,
        "memos": n,
        "archived": int(row["archived"] or 0) if n else 0,
        "first": (row["first"] or "")[:10] if n else "",
        "last": (row["last"] or "")[:10] if n else "",
    }


def delete_by_source(source: str) -> int:
    """한 소스에서 가져온 메모를 통째로 지운다. 지운 건수를 돌려준다.

    파생물(chunks/facets/todos)은 FK CASCADE 로 따라 지워지지만 memo_fts 는
    가상 테이블이라 외래키가 안 걸린다 — 직접 지우지 않으면 지워진 메모가
    검색 결과에 유령으로 남는다.

    source 를 통째로 지우므로 손으로 쓴 메모('web')를 넘기면 그것도 지워진다.
    막는 것은 호출자(API/CLI)의 몫이다.
    """
    ids = [int(r["id"]) for r in db.query("SELECT id FROM memos WHERE source=?", (source,))]
    if not ids:
        return 0
    conn = db.connect()
    with conn:  # 하나라도 실패하면 통째로 되돌린다 — 반쯤 지워진 상태가 제일 나쁘다
        conn.executemany("DELETE FROM memo_fts WHERE rowid=?", [(i,) for i in ids])
        conn.execute("DELETE FROM memos WHERE source=?", (source,))
    _search_cache.invalidate()
    return len(ids)


def set_flag(memo_id: int, *, pinned: bool | None = None, archived: bool | None = None) -> dict:
    if pinned is not None:
        db.execute("UPDATE memos SET pinned=? WHERE id=?", (1 if pinned else 0, memo_id))
    if archived is not None:
        db.execute("UPDATE memos SET archived=? WHERE id=?", (1 if archived else 0, memo_id))
        _search_cache.invalidate()  # 보관된 메모는 검색 인덱스에서 빠져야 한다
    return get_memo(memo_id)


def toggle_todo(todo_id: int, done: bool) -> None:
    todos.update(todo_id, {"done": done})


def _index_fts(memo_id: int, body: str) -> None:
    db.execute("DELETE FROM memo_fts WHERE rowid=?", (memo_id,))
    db.execute(
        "INSERT INTO memo_fts(rowid, grams, raw) VALUES(?,?,?)",
        (memo_id, textutil.ngram_index_text(body), textutil.normalize(body).lower()),
    )


# --------------------------------------------------------------------------- 읽기


def _memo_with_file_label(row) -> dict:
    memo = dict(row)
    if memo["source"] == "document":
        # 문서 가져오기는 메모마다 파일명과 페이지·시트를 본문 머리말에 보관한다.
        lines = memo["body"].split("\n", 3)
        if len(lines) >= 3 and lines[1].startswith("원본 파일: ") and lines[2].startswith("원본 위치: "):
            memo["file_name"] = lines[1].removeprefix("원본 파일: ")
            memo["file_label"] = memo["file_name"] + " · " + lines[2].removeprefix("원본 위치: ")
    elif memo["source"] == "files" and memo.get("external_id"):
        memo["file_label"] = memo["external_id"].replace("\\", "/").rsplit("/", 1)[-1]
    return memo


def get_memo(memo_id: int, *, with_facets: bool = True) -> dict:
    row = db.one("SELECT * FROM memos WHERE id=?", (memo_id,))
    if not row:
        raise KeyError(f"메모 {memo_id} 없음")
    memo = _memo_with_file_label(row)
    if with_facets:
        if memo["source"] in IMPORT_SOURCES:
            memo["tag_reference_pattern"] = extract.IMPORT_REFERENCE.pattern
        memo["facets"] = facets_of(memo_id)
        memo["todos"] = [todos.public(dict(r)) for r in db.query(
            "SELECT * FROM todos WHERE memo_id=? AND active=1 AND status!='dismissed' ORDER BY id", (memo_id,))]
    return memo


def facets_of(memo_id: int) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in db.query("SELECT kind, value FROM facets WHERE memo_id=?", (memo_id,)):
        out.setdefault(row["kind"], []).append(row["value"])
    return out


def tag_list(tag: str | None = None, tags: list[str] | None = None) -> list[str]:
    """`tag` 하나든 `tags` 여럿이든 하나의 목록으로. 여러 개면 AND 로 좁힌다."""
    out: list[str] = []
    for raw in ([tag] if tag else []) + list(tags or []):
        name = str(raw or "").strip().lstrip("#").strip()
        if name and name not in out:
            out.append(name)
    return out


def memo_filter_sql(*, tag=None, tags=None, person=None, since=None, until=None, archived=False):
    """목록과 검색에 공통으로 적용할 memos m의 조건과 바인딩 값."""
    clauses = ["m.archived=?"]
    params = [int(archived)]
    for name in tag_list(tag, tags):
        clauses.append("m.id IN (SELECT memo_id FROM facets WHERE kind='tag' AND value=?)")
        params.append(name)
    if person:
        clauses.append("m.id IN (SELECT memo_id FROM facets WHERE kind='person' AND value=?)")
        params.append(person)
    if since:
        clauses.append("m.created_at >= ?")
        params.append(since)
    if until:
        clauses.append("m.created_at <= ?")
        params.append(until + "T23:59:59" if len(until) == 10 else until)
    return " AND ".join(clauses), params


def list_memos(
    *,
    limit: int = 50,
    offset: int = 0,
    tag: str | None = None,
    tags: list[str] | None = None,
    person: str | None = None,
    since: str | None = None,
    until: str | None = None,
    archived: bool = False,
    ids_only: bool = False,
) -> list[dict]:
    where, params = memo_filter_sql(tag=tag, tags=tags, person=person, since=since, until=until, archived=archived)
    columns = "m.id" if ids_only else "m.*"
    rows = db.query(f"SELECT {columns} FROM memos m WHERE {where} "
                    "ORDER BY m.pinned DESC, m.updated_at DESC, m.id DESC LIMIT ? OFFSET ?", [*params, limit, offset])
    if ids_only:
        return [dict(row) for row in rows]
    out = []
    for row in rows:
        memo = _memo_with_file_label(row)
        memo["facets"] = facets_of(memo["id"])
        out.append(memo)
    return out


def stats() -> dict:
    total = db.one("SELECT COUNT(*) c FROM memos WHERE archived=0")["c"]
    chunks = db.one("SELECT COUNT(*) c FROM chunks")["c"]
    embedded = db.one("SELECT COUNT(*) c FROM chunks WHERE embedding IS NOT NULL")["c"]
    pending = db.one("SELECT COUNT(*) c FROM memos WHERE enriched_at IS NULL AND archived=0")["c"]
    open_todos = db.one("SELECT COUNT(*) c FROM todos t JOIN memos m ON m.id=t.memo_id "
                        "WHERE t.active=1 AND t.status IN ('open','waiting') AND m.archived=0")["c"]
    # DB 에 실제로 들어있는 임베딩 모델. 현재 프로세스의 임베더와 다를 수 있어서
    # (모델을 아직 안 올린 명령 등) 둘 다 보여줘야 오해가 없다.
    stored = [
        {"model": r["model"], "chunks": r["n"]}
        for r in db.query("SELECT model, COUNT(*) n FROM chunks GROUP BY model ORDER BY n DESC")
    ]
    return {
        "memos": total,
        "chunks": chunks,
        "embedded": embedded,
        "pending": pending,
        "open_todos": open_todos,
        "embedder": embed.status(),
        "stored_embeddings": stored,
        "llm_enabled": settings.provider_ready(),
        "llm_provider": settings.provider_name(),
        "llm_model": settings.provider_config().get("model", ""),
        "db_path": str(config.DB_PATH),
    }


def top_facets(kind: str, limit: int = 30) -> list[dict]:
    rows = db.query(
        "SELECT value, COUNT(*) n FROM facets WHERE kind=? GROUP BY value ORDER BY n DESC, value LIMIT ?",
        (kind, limit),
    )
    return [{"value": r["value"], "count": r["n"]} for r in rows]


def open_todos(limit: int = 100) -> list[dict]:
    return todos.board(limit=limit)["items"]


# --------------------------------------------------------------------------- 파생물


def enrich(memo_id: int) -> bool:
    """청킹 → 임베딩 → 규칙 추출.

    임베딩(느림)은 트랜잭션 밖에서 먼저 끝내고, DB 반영만 한 트랜잭션으로 묶는다.
    큐에 남아 있는 사이 메모가 지워질 수 있으므로 트랜잭션 안에서 존재를 다시 확인한다.
    """
    row = db.one("SELECT * FROM memos WHERE id=?", (memo_id,))
    if not row:
        return False
    body = row["body"]
    created = _parse(row["created_at"])

    pieces = textutil.chunk(body, config.CHUNK_TARGET, config.CHUNK_MAX)
    vectors, model_name = embed.encode(pieces)
    facets = extract.extract(body, created, imported=row["source"] in IMPORT_SOURCES)

    conn = db.connect()
    with conn:  # 예외 시 자동 롤백
        # SELECT 는 sqlite3 의 암시적 트랜잭션을 시작하지 않는다. 먼저 쓰기 잠금을
        # 잡아야 존재 확인과 파생물 교체 사이에 다른 스레드가 메모를 지우지 못한다.
        conn.execute("BEGIN IMMEDIATE")
        still_there = conn.execute("SELECT body,created_at FROM memos WHERE id=?", (memo_id,)).fetchone()
        if still_there is None or still_there["body"] != body or still_there["created_at"] != row["created_at"]:
            return False  # 삭제됐거나 그 사이 또 수정됨 — 뒤따르는 작업이 처리한다

        # 할 일은 고정 ID와 사용자 결정을 유지하고 추출 결과만 갱신한다.
        conn.execute("DELETE FROM chunks WHERE memo_id=?", (memo_id,))
        conn.execute("DELETE FROM facets WHERE memo_id=?", (memo_id,))

        for seq, (text, vec) in enumerate(zip(pieces, vectors)):
            conn.execute(
                "INSERT INTO chunks(memo_id, seq, text, model, dim, embedding) VALUES(?,?,?,?,?,?)",
                (memo_id, seq, text, model_name, int(vec.shape[0]), embed.to_blob(vec)),
            )
        for kind in ("tag", "person", "link", "date", "decision", "question"):
            for value in facets.get(kind, []):
                conn.execute(
                    "INSERT OR IGNORE INTO facets(memo_id, kind, value) VALUES(?,?,?)",
                    (memo_id, kind, value[:500]),
                )
        todos.sync(conn, dict(row))
        conn.execute("UPDATE memos SET enriched_at=? WHERE id=?", (now_iso(), memo_id))

    _search_cache.invalidate()
    # 인코딩 도중 실제 모델이 준비되면 업그레이드 조회가 이 작업을 놓칠 수 있다.
    # 방금 저장한 임시 벡터도 새 모델로 처리되도록 다시 예약한다.
    current_model = embed.current().name
    if model_name != current_model and current_model != embed.HASH_MODEL:
        enqueue(memo_id)
    return True


def enqueue(memo_id: int) -> None:
    _jobs.put(memo_id)
    start_worker()


def start_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker and _worker.is_alive():
            return
        _worker = threading.Thread(target=_run_worker, name="enrich", daemon=True)
        _worker.start()


def _run_worker() -> None:
    while True:
        memo_id = _jobs.get()
        if memo_id is None:
            return
        try:
            enrich(memo_id)
        except Exception:
            log.exception("메모 %s 보강 실패", memo_id)
        finally:
            _jobs.task_done()


def queue_size() -> int:
    return _jobs.qsize()


def reindex_pending() -> int:
    """미보강 메모를 복구하고, 실제 모델이 준비된 뒤에만 기존 벡터를 교체한다."""
    model = embed.current().name
    rows = db.query(
        "SELECT m.id FROM memos m WHERE m.enriched_at IS NULL "
        "OR NOT EXISTS (SELECT 1 FROM chunks c WHERE c.memo_id=m.id) "
        "OR (? != ? AND EXISTS (SELECT 1 FROM chunks c "
        "WHERE c.memo_id=m.id AND c.model IS NOT ?))",
        (model, embed.HASH_MODEL, model),
    )
    for row in rows:
        _jobs.put(row["id"])
    if rows:
        start_worker()
    return len(rows)


def reindex_all() -> int:
    rows = db.query("SELECT id FROM memos")
    for row in rows:
        _jobs.put(row["id"])
    start_worker()
    return len(rows)


# --------------------------------------------------------------------------- 벡터 캐시


class _VectorCache:
    """검색용 임베딩 행렬을 메모리에 들고 있는다. 개인 규모(수만 건)에선 충분하다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dirty = True
        self._matrix = None
        self._meta: list[tuple[int, int, str]] = []  # (chunk_id, memo_id, text)
        self._model = ""

    def invalidate(self) -> None:
        with self._lock:
            self._dirty = True

    def get(self):
        import numpy as np

        model = embed.current().name
        with self._lock:
            if not self._dirty and self._model == model and self._matrix is not None:
                return self._matrix, self._meta

            rows = db.query(
                "SELECT c.id, c.memo_id, c.text, c.dim, c.embedding FROM chunks c "
                "JOIN memos m ON m.id=c.memo_id "
                "WHERE c.embedding IS NOT NULL AND c.model = ? AND m.archived = 0",
                (model,),
            )
            meta: list[tuple[int, int, str]] = []
            vecs = []
            for r in rows:
                vecs.append(embed.from_blob(r["embedding"], r["dim"]))
                meta.append((r["id"], r["memo_id"], r["text"]))
            matrix = np.vstack(vecs) if vecs else np.zeros((0, embed.current().dim), dtype="float32")
            self._matrix, self._meta, self._model, self._dirty = matrix, meta, model, False
            return matrix, meta


_search_cache = _VectorCache()


def vector_index():
    return _search_cache.get()


def invalidate_cache() -> None:
    _search_cache.invalidate()
