"""FastAPI 앱. 웹 UI + 외부 도구(LLM/스크립트)가 쓸 REST."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from urllib.parse import quote, urlsplit

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import (
    __version__,
    config,
    ai_history,
    collection_analysis,
    collection_store,
    context,
    db,
    documents,
    embed,
    excel_collection,
    exchange,
    generate,
    importers,
    llm,
    memo_windows,
    organize,
    providers,
    search,
    settings,
    store,
    stt,
    stt_live,
    tags,
    todos,
    trash,
    calendar_import,
    schedule_tags,
    schedule_share,
    schedule_receive,
    todo_ai,
    workflows,
)
from .source_tags import IMPORT_SOURCES

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


def _prepare_search() -> None:
    started = time.monotonic()
    try:
        store.backfill_source_tags()
        trash.purge_expired()   # 30일 지난 휴지통 메모는 앱을 켤 때 완전히 지운다
        todos.refresh_pending()
        embed.ensure_loaded_async()
        count = store.reindex_pending()
        log.info("검색 준비: 재색인 %d건 예약 (%.3fs)", count, time.monotonic() - started)
    except Exception:
        log.exception("검색 준비 실패 — 메모 읽기와 저장은 계속 사용할 수 있습니다")
    finally:
        db.close()


async def _prepare_search_later() -> None:
    # 첫 화면과 초안 요청에 먼저 응답한다. 전체 메모 조회도 이벤트 루프 밖에서 한다.
    await asyncio.sleep(1.0)
    await run_in_threadpool(_prepare_search)


def _model_upgraded(name: str) -> None:
    store.reindex_pending()


@asynccontextmanager
async def lifespan(app: FastAPI):
    started = time.monotonic()
    config.ensure_home()
    db.init()
    settings.migrate_legacy()
    embed.on_upgrade(_model_upgraded)
    store.start_worker()
    preparation = asyncio.create_task(_prepare_search_later())
    log.info("메모 API 준비 완료 (%.3fs)", time.monotonic() - started)
    try:
        yield
    finally:
        preparation.cancel()
        with suppress(asyncio.CancelledError):
            await preparation
        embed.off_upgrade(_model_upgraded)
        db.close()


app = FastAPI(title="memoinall", version=__version__, lifespan=lifespan)


@app.get("/api/health")
def health():
    # 창 표시 여부는 모델/통계/벡터 인덱스에 의존하지 않는다.
    return {"status": "ok"}


# --------------------------------------------------------------------------- 메모


@app.get("/api/starter")
def starter_status():
    if db.get_meta("starter_visible") != "1":
        return {"visible": False}
    marks = ",".join("?" for _ in IMPORT_SOURCES)
    return {
        "visible": True,
        "imported": bool(db.one(f"SELECT 1 FROM memos WHERE source IN ({marks}) LIMIT 1", IMPORT_SOURCES)),
        "tagged": bool(db.one("SELECT 1 FROM tag_defs LIMIT 1")),
        "ai_configured": settings.provider_ready(),
    }


@app.put("/api/starter")
def set_starter_visibility(visible: bool = Body(..., embed=True)):
    db.set_meta("starter_visible", "1" if visible else "0")
    return {"visible": visible}


@app.post("/api/memos")
def create_memo(payload: dict = Body(...)):
    try:
        # tags 로 넘어온 것은 본문 끝에 #태그 로 붙인다. 태그의 원본은 늘 본문이라야
        # 내보낸 파일을 받은 쪽에서도 태그가 살아난다.
        body = tags.append_to_body(payload.get("body", ""), payload.get("tags") or [])
        memo = store.add_memo(body, payload.get("source", "web"))
        if isinstance(payload.get("draft_body"), str):
            db.execute("UPDATE meta SET value='' WHERE key='capture_draft' AND value=?",
                       (payload["draft_body"],))
        return memo
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/memos")
def list_memos(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tag: str | None = None,
    # 모듈 tags 를 가리지 않도록 이름을 달리 받는다 — 가려지면 이 함수 안에서
    # tags.xxx 가 조용히 문자열을 참조하게 된다.
    tag_csv: str | None = Query(None, alias="tags"),
    person: str | None = None,
    since: str | None = None,
    until: str | None = None,
    archived: bool = False,
):
    items = store.list_memos(
        limit=limit + 1, offset=offset, tag=tag, tags=_csv(tag_csv), person=person,
        since=since, until=until, archived=archived,
    )
    return {"items": items[:limit], "has_more": len(items) > limit,
            "next_offset": offset + min(len(items), limit)}


@app.get("/api/draft")
def read_draft():
    # 데스크톱은 실행마다 포트가 달라 localStorage 만으로는 초안을 복원할 수 없다.
    return {"body": db.get_meta("capture_draft", "")}


@app.put("/api/draft")
def write_draft(payload: dict = Body(...)):
    body = payload.get("body")
    if not isinstance(body, str):
        raise HTTPException(400, "초안 본문은 문자열이어야 합니다.")
    db.set_meta("capture_draft", body)
    return {"ok": True}


def _csv(value: str | None) -> list[str]:
    """쉼표로 붙여 보낸 태그 목록. 쿼리스트링에 배열을 넣는 것보다 다루기 쉽다."""
    return [t.strip().lstrip("#").strip() for t in str(value or "").split(",") if t.strip()]


@app.get("/api/memos/{memo_id}")
def read_memo(memo_id: int):
    try:
        memo = store.get_memo(memo_id)
    except KeyError:
        raise HTTPException(404, "메모를 찾을 수 없습니다.")
    memo["similar"] = [
        {"id": s["id"], "title": s["title"], "created_at": s["created_at"], "updated_at": s["updated_at"], "score": s["score"]}
        for s in search.similar(memo_id)
    ]
    return memo


@app.put("/api/memos/{memo_id}")
def edit_memo(memo_id: int, payload: dict = Body(...)):
    expected = payload.get("expected_body")
    if expected is not None and not isinstance(expected, str):
        raise HTTPException(400, "편집을 시작한 본문은 문자열이어야 합니다.")
    try:
        return store.update_memo(memo_id, payload.get("body", ""), expected_body=expected)
    except store.MemoEditConflict as exc:
        raise HTTPException(409, str(exc))
    except KeyError:
        raise HTTPException(404 if expected is not None else 400, "원본 메모가 삭제되었습니다.")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.patch("/api/memos/{memo_id}")
def flag_memo(memo_id: int, payload: dict = Body(...)):
    flags = {key: payload.get(key) for key in ("pinned", "archived")}
    if any(value is not None and not isinstance(value, bool) for value in flags.values()):
        raise HTTPException(400, "고정·보관 값은 참/거짓이어야 합니다.")
    try:
        return store.set_flag(memo_id, **flags)
    except KeyError:
        raise HTTPException(404, "메모를 찾을 수 없습니다.")


@app.delete("/api/memos/{memo_id}")
def remove_memo(memo_id: int):
    """지우면 휴지통으로 간다. 30일 안에 되살릴 수 있다."""
    try:
        return {"ok": True, "trash": trash.move(memo_id)}
    except KeyError:
        raise HTTPException(404, "메모를 찾을 수 없습니다.")


@app.get("/api/memo-windows")
def list_memo_windows():
    """항상 위에 띄워 둔 메모(최대 10개). 창을 여닫는 일은 데스크톱 연결(open_memo_window)이 한다."""
    return memo_windows.status()


@app.get("/api/trash")
def list_trash():
    return {"items": trash.items(), "keep_days": trash.KEEP_DAYS}


@app.post("/api/trash/{memo_id}/restore")
def restore_memo(memo_id: int):
    try:
        return trash.restore(memo_id)
    except KeyError:
        raise HTTPException(404, "휴지통에 없는 메모입니다. 이미 되살렸거나 완전히 지웠을 수 있습니다.")
    except trash.Conflict as exc:
        raise HTTPException(409, str(exc))


@app.delete("/api/trash/{memo_id}")
def purge_memo(memo_id: int):
    try:
        trash.purge(memo_id)
    except KeyError:
        raise HTTPException(404, "휴지통에 없는 메모입니다.")
    return {"ok": True}


@app.delete("/api/trash")
def empty_trash():
    return {"ok": True, "deleted": trash.empty()}


# --------------------------------------------------------------------------- 검색/컨텍스트


class SavedSearch(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    q: str = ""
    tags: list[str] = Field(default_factory=list)
    person: str | None = None
    period: str = "all"
    since: str | None = None
    until: str | None = None


@app.get("/api/saved-searches")
def saved_searches():
    return {"items": [dict(row) for row in db.query("SELECT id, name FROM saved_searches ORDER BY id")]}


@app.post("/api/saved-searches")
def save_search(preset: SavedSearch):
    name = preset.name.strip()
    if not name:
        raise HTTPException(400, "검색 이름을 입력하세요.")
    try:
        since, until = workflows.period_bounds(preset.period, preset.since, preset.until)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    filters = {"q": preset.q.strip(), "tags": store.tag_list(tags=preset.tags),
               "person": (preset.person or "").strip() or None, "period": preset.period,
               "since": since if preset.period == "custom" else None,
               "until": until if preset.period == "custom" else None}
    if not (filters["q"] or filters["tags"] or filters["person"] or since or until):
        raise HTTPException(400, "검색어나 태그, 사람, 기간 중 하나를 선택하세요.")
    try:
        with db.connect() as conn:
            row_id = conn.execute("INSERT INTO saved_searches(name, filters_json) VALUES (?, ?)",
                                  (name, json.dumps(filters, ensure_ascii=False))).lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, "같은 이름의 검색이 있습니다. 다른 이름을 입력하세요.")
    return {"id": row_id, "name": name}


@app.get("/api/saved-searches/{search_id}")
def open_saved_search(search_id: int):
    row = db.one("SELECT filters_json FROM saved_searches WHERE id=?", (search_id,))
    if not row:
        raise HTTPException(404, "저장된 검색을 찾을 수 없습니다.")
    filters = json.loads(row["filters_json"])
    filters["since"], filters["until"] = workflows.period_bounds(filters["period"], filters["since"], filters["until"])
    return filters


@app.delete("/api/saved-searches/{search_id}")
def delete_saved_search(search_id: int):
    db.execute("DELETE FROM saved_searches WHERE id=?", (search_id,))
    return {"ok": True}


@app.get("/api/search")
def do_search(
    q: str = Query(""),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0, le=10000),
    tag: str | None = None,
    tag_csv: str | None = Query(None, alias="tags"),
    person: str | None = None,
    since: str | None = None,
    until: str | None = None,
):
    hits = search.feed_page(q, offset, limit, tag=tag, tags=_csv(tag_csv), person=person, since=since, until=until)
    items = hits[:limit]
    return {"query": q, "count": len(items), "items": items,
            "has_more": len(hits) > limit, "next_offset": offset + len(items)}


@app.get("/api/search/result-ids")
def search_result_ids(q: str = "", tag_csv: str | None = Query(None, alias="tags"),
                      person: str | None = None, since: str | None = None, until: str | None = None):
    try:
        ids = search.feed_result_ids(q, tags=_csv(tag_csv), person=person, since=since, until=until)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ids": ids}


@app.get("/api/context")
def get_context(
    q: str,
    budget: int = 2000,
    limit: int = 12,
    tag: str | None = None,
    person: str | None = None,
    since: str | None = None,
    until: str | None = None,
    full: bool = False,
):
    return context.build(q, budget_tokens=budget, limit=limit, tag=tag, person=person, since=since, until=until, full_body=full)


@app.get("/api/context.txt", response_class=PlainTextResponse)
def get_context_text(q: str, budget: int = 2000, limit: int = 12, full: bool = False):
    """파이프로 바로 넘기기 좋은 평문 버전."""
    return context.build(q, budget_tokens=budget, limit=limit, full_body=full)["prompt"]


ASK_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


@app.post("/api/ask")
def ask(payload: dict = Body(...)):
    """내 메모를 근거로 답한다. tags·person·since·until 로 검색창의 조건을 그대로 걸 수 있다.

    prompt_only 요청은 로컬에서 근거와 요청문만 준비한다.
    require_ai 를 지정한 기존 호출자는 AI 미설정 시 409를 받는다.
    """
    q = payload.get("q")
    if not isinstance(q, str) or not q.strip():
        raise HTTPException(400, "질문을 적어 주세요.")
    q = q.strip()
    if len(q) > 2000:
        raise HTTPException(400, "질문은 2,000자까지 적을 수 있습니다.")
    if payload.get("require_ai") and not llm.available():
        raise HTTPException(409, "이 요청에는 AI 연결이 필요합니다. 설정에서 AI를 연결해 주세요.")
    filters: dict = {}
    raw_tags = payload.get("tags")
    if raw_tags is not None:
        if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags) or len(raw_tags) > 20:
            raise HTTPException(400, "태그 조건이 올바르지 않습니다.")
        filters["tags"] = [t.strip().lstrip("#").strip() for t in raw_tags if t.strip().lstrip("#").strip()]
    for key in ("person", "since", "until"):
        value = payload.get(key)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or (key != "person" and not ASK_DATE.fullmatch(value)):
            raise HTTPException(400, "검색 조건이 올바르지 않습니다.")
        filters[key] = value
    try:
        budget = min(max(int(payload.get("budget", 3000)), 500), 8000)
        limit = min(max(int(payload.get("limit", 12)), 1), 30)
    except (TypeError, ValueError):
        raise HTTPException(400, "budget·limit 은 숫자여야 합니다.")
    memo_ids = _memo_ids(payload.get("memo_ids"))
    try:
        return llm.answer(q, budget_tokens=budget, limit=limit, memo_ids=memo_ids,
                          prompt_only=payload.get("prompt_only") is True, **filters)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# --------------------------------------------------------------------------- 정리


@app.get("/api/clusters")
def get_clusters(k: int | None = None, since: str | None = None, until: str | None = None):
    return {"clusters": organize.cluster(k, since=since, until=until)}


@app.get("/api/rollup")
def get_rollup(period: str = "week", anchor: str | None = None):
    data = organize.rollup(period, anchor)
    data["prompt"] = organize.rollup_prompt(data)
    return data


@app.post("/api/digest")
def make_digest(payload: dict = Body(default={})):
    return llm.digest(payload.get("period", "week"), payload.get("anchor"))


@app.get("/api/facets/{kind}")
def get_facets(kind: str, limit: int = 30):
    if kind not in {"tag", "person", "link", "date", "decision", "question"}:
        raise HTTPException(400, "알 수 없는 파셋 종류")
    return {"items": store.top_facets(kind, limit)}


# --------------------------------------------------------------------------- 내 태그


@app.get("/api/tags")
def get_tags(suggested_limit: int = Query(12, ge=1, le=100)):
    """정해 둔 태그 + 아직 등록 안 한 자주 쓰는 태그(권유용)."""
    return {
        "items": tags.all_tags(),
        "colors": tags.COLORS,
        "suggested": tags.unregistered(suggested_limit),
    }


@app.get("/api/tags/board")
def tag_board(per: int = Query(5, ge=1, le=20)):
    """내 태그별로 메모를 모아 보는 화면."""
    return tags.board(per)


@app.post("/api/tags")
def create_tag(payload: dict = Body(...)):
    try:
        return tags.add(payload.get("name", ""), color=payload.get("color", ""),
                        note=payload.get("note", ""))
    except tags.TagError as exc:
        raise HTTPException(400, str(exc))


@app.put("/api/tags/{name}")
def edit_tag(name: str, payload: dict = Body(...)):
    """이름·색·설명을 고친다. 이름을 바꾸면 메모 본문의 태그도 같이 바뀐다."""
    try:
        if payload.get("name") and payload["name"] != name:
            out = tags.rename(name, payload["name"])
            name = out["name"]
        else:
            out = tags.get(name)
        if payload.get("color") is not None or payload.get("note") is not None:
            out = {**tags.update(name, color=payload.get("color"), note=payload.get("note")),
                   "memos_changed": out.get("memos_changed", 0)}
        return out
    except tags.TagError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/tags/{name}")
def delete_tag(name: str, purge: bool = False):
    """목록에서 뺀다. purge=true 면 메모 본문에서도 지운다(되돌릴 수 없음)."""
    try:
        return tags.remove(name, purge=purge)
    except tags.TagError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/tags/order")
def order_tags(payload: dict = Body(...)):
    order = payload.get("order")
    if not isinstance(order, list):
        raise HTTPException(400, "order 는 태그 이름 목록이어야 합니다.")
    return {"items": tags.reorder([str(x) for x in order])}


@app.post("/api/tags/adopt")
def adopt_tags(payload: dict = Body(...)):
    """이미 본문에 쓰던 태그를 목록으로 데려온다."""
    names = payload.get("names")
    if not isinstance(names, list):
        raise HTTPException(400, "names 는 태그 이름 목록이어야 합니다.")
    return {"added": tags.adopt([str(x) for x in names]), "items": tags.all_tags()}


@app.get("/api/todos")
def get_todos(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
              view: str = "all", today: str | None = None, tag: str | None = None):
    try:
        return {**todos.board(limit=limit, offset=offset, view=view, today=today, tag=tag), "ai": todo_ai.availability()}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.patch("/api/todos/{todo_id}")
def patch_todo(todo_id: int, payload: dict = Body(...)):
    try:
        return {"ok": True, "item": todos.update(todo_id, payload)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0])) from exc


@app.post("/api/todos")
def create_todo(payload: dict = Body(...)):
    try:
        return {"ok": True, "item": todos.create(payload)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/todos/calendar")
def get_todo_calendar(month: str, selected: str | None = None, today: str | None = None,
                      limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0), tag: str | None = None,
                      tz: str | None = None, memo_offset: int = Query(0, ge=0)):
    try:
        return {**todos.calendar_view(month=month, selected=selected, today=today, limit=limit, offset=offset,
                                      tag=tag, tz=tz, memo_offset=memo_offset),
                "ai": todo_ai.availability()}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _calendar_request(operation, *args):
    try:
        return operation(*args)
    except calendar_import.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0])) from exc


@app.get("/api/schedule/tags")
def schedule_tag_choices():
    return {"items": schedule_tags.choices()}


@app.patch("/api/schedule/items/{item_id}/tags")
def update_schedule_tags(item_id: str, payload: dict = Body(...)):
    return _calendar_request(schedule_tags.update, item_id, payload)


@app.post("/api/schedule/share/preview")
def preview_schedule_share(payload: dict = Body(...)):
    return _calendar_request(schedule_share.preview, payload)


@app.post("/api/schedule/share/{plan_id}/export")
def export_schedule_share(plan_id: str, payload: dict = Body(...)):
    return _calendar_request(schedule_share.export, plan_id, payload.get("selected"))


@app.post("/api/schedule/receive/preview")
def preview_schedule_receive(payload: dict = Body(...)):
    """휴대폰 앱이 QR 로 보낸 일정을 넣기 전에 확인한다. 잠긴 일정이면 비밀번호를 달라고 알린다."""
    try:
        return schedule_receive.preview(str(payload.get("content") or ""), str(payload.get("password") or ""))
    except exchange.PasswordRequired:
        return {"needs_password": True, "items": [], "skipped": 0, "encrypted": True}
    except exchange.ExchangeError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/schedule/receive/apply")
def apply_schedule_receive(payload: dict = Body(...)):
    try:
        return schedule_receive.apply(str(payload.get("content") or ""), str(payload.get("password") or ""),
                                      payload.get("selected"))
    except ValueError as exc:   # ExchangeError 포함
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/calendars")
def get_calendars():
    return {"items": calendar_import.sources()}


@app.post("/api/calendars/preview")
async def preview_calendar(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > calendar_import.MAX_BYTES * 3 + 10000:
            raise HTTPException(413, "일정 파일은 2MB 이하만 가져올 수 있습니다.")
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, UnicodeError):
        raise HTTPException(400, "가져올 캘린더 정보를 확인해 주세요.") from None
    return await run_in_threadpool(_calendar_request, calendar_import.preview, payload)


@app.post("/api/calendars/plans/{plan_id}/apply")
def apply_calendar(plan_id: str):
    return _calendar_request(calendar_import.apply, plan_id)


@app.post("/api/calendars/{source_id}/preview")
def refresh_calendar(source_id: int, payload: dict = Body(default={})):
    return _calendar_request(calendar_import.refresh_preview, source_id, payload)


@app.delete("/api/calendars/{source_id}")
def disconnect_calendar(source_id: int):
    return _calendar_request(calendar_import.disconnect, source_id)


def _todo_ai_request(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except todo_ai.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0])) from exc
    except providers.Unavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except providers.ProviderError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/todos/ai/preview")
def preview_todo_ai(payload: dict = Body(...)):
    return _todo_ai_request(todo_ai.preview, days=payload.get("days", 30), today=payload.get("today"))


@app.post("/api/todos/ai/{plan_id}/apply")
def apply_todo_ai(plan_id: str, payload: dict = Body(...)):
    return _todo_ai_request(todo_ai.apply, plan_id, payload.get("selected"))


@app.post("/api/todos/ai/{plan_id}/undo")
def undo_todo_ai(plan_id: str):
    return _todo_ai_request(todo_ai.undo, plan_id)


# --------------------------------------------------------------------------- 가져오기


@app.get("/api/import/sources")
def import_sources(path: str | None = None, shared: str | None = None):
    """각 소스의 가용 여부. UI 가 켜고 끌 판단을 여기서 한다."""
    from .source_tags import SOURCE_TAGS

    out = []
    for imp in importers.all_importers(files_path=path, shared_path=shared):
        available = imp.available()
        out.append(
            {
                "name": imp.name,
                "label": imp.label,
                "available": available,
                "path": str(imp.path or ""),
                "reason": "" if available else imp.unavailable_reason(),
                "network": imp.name in ("redmine", "notion"),
                "source_tag": SOURCE_TAGS.get(imp.name, ""),
                # 이미 가져와 있는 양. 다시 가져올지 지울지 판단할 근거가 된다.
                "stored": store.count_by_source(imp.name),
            }
        )
    return {"sources": out}


@app.post("/api/import/reset")
def import_reset(payload: dict = Body(default={})):
    """한 소스에서 가져온 메모를 통째로 지운다.

    되돌릴 수 없으므로 confirm 을 명시적으로 받는다. 지우는 대상은 임포터가
    만든 source 로 한정한다 — 손으로 쓴 메모는 이 경로로 지워지면 안 된다.
    """
    source = str(payload.get("source") or "")
    if source not in importers.SOURCE_NAMES:
        raise HTTPException(
            400,
            f"초기화할 수 없는 소스: {source or '(없음)'} "
            f"(가능: {', '.join(importers.SOURCE_NAMES)})",
        )
    before = store.count_by_source(source)
    if not payload.get("confirm"):
        # 미리보기 — 몇 건이 지워질지만 알려주고 아무것도 건드리지 않는다.
        return {"deleted": 0, "confirmed": False, "stored": before}
    deleted = store.delete_by_source(source)
    return {"deleted": deleted, "confirmed": True, "stored": store.count_by_source(source)}


@app.get("/api/import/sticky/raw")
def sticky_raw(limit: int = 3):
    """가공 전 원문 — 저장 형식이 예상과 다를 때 원인을 눈으로 확인하려고."""
    imp = importers.get_importer("sticky")
    if not imp.available():
        raise HTTPException(400, imp.unavailable_reason())
    return {"rows": imp.raw_rows(max(1, min(limit, 20)))}


@app.post("/api/import/redmine/test")
def redmine_test(payload: dict = Body(default={})):
    """가져오기 전에 주소·키를 확인한다. 저장 전 입력값으로도 시험할 수 있다."""
    return importers.build_redmine(**_redmine_opts(payload)).test_connection()


@app.post("/api/import/redmine/projects")
def redmine_projects(payload: dict = Body(default={})):
    imp = importers.build_redmine(**_redmine_opts(payload))
    if not imp.available():
        raise HTTPException(400, imp.unavailable_reason())
    return {"projects": imp.list_projects()}


def _redmine_opts(payload: dict) -> dict:
    """UI 가 저장 전 값을 그대로 넘길 수 있게 매핑한다."""
    keys = ("url", "api_key", "projects", "kinds", "limit", "since", "include_notes")
    return {f"redmine_{k}": payload.get(k) for k in keys if payload.get(k) is not None}


@app.post("/api/import/notion/test")
def notion_test(payload: dict = Body(default={})):
    """가져오기 전에 토큰과 연결한 페이지를 확인한다. 저장 전 입력값으로도 시험할 수 있다."""
    try:
        return importers.build_notion(**_notion_opts(payload)).test_connection()
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _notion_opts(payload: dict) -> dict:
    """화면의 저장 전 값(token·limit·since)을 그대로 넘긴다. 날짜는 YYYY-MM-DD 만 받는다."""
    since = payload.get("since")
    if since not in (None, "") and (not isinstance(since, str) or not ASK_DATE.fullmatch(since)):
        raise ValueError("‘이후 수정분만’ 날짜는 YYYY-MM-DD 형식으로 적어 주세요.")
    limit = payload.get("limit")
    if limit not in (None, "") and (type(limit) is not int or not 1 <= limit <= 5000):
        raise ValueError("최대 페이지 수는 1~5000 사이의 숫자로 적어 주세요.")
    token = payload.get("token")
    if token is not None and not isinstance(token, str):
        raise ValueError("토큰이 올바르지 않습니다.")
    return {f"notion_{k}": v for k, v in (("token", token), ("limit", limit), ("since", since)) if v is not None}


# --------------------------------------------------------------------------- 내보내기


def _memo_ids(value) -> list[int] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > 1000 or any(
        not isinstance(i, int) or isinstance(i, bool) or i <= 0 for i in value
    ):
        raise HTTPException(400, "메모는 양의 정수 ID 목록으로 최대 1000건까지 선택하세요.")
    return list(dict.fromkeys(value))


def _export_filters(payload: dict) -> dict:
    return {
        "ids": _memo_ids(payload.get("ids")),
        "q": str(payload.get("q") or ""),
        "tag": payload.get("tag") or None,
        "tags": [str(t).lstrip("#") for t in (payload.get("tags") or []) if str(t).strip()],
        "person": payload.get("person") or None,
        "source": payload.get("source") or None,
        "since": payload.get("since") or None,
        "until": payload.get("until") or None,
        "archived": bool(payload.get("archived")),
        "limit": max(1, min(int(payload.get("limit") or 10000), 100000)),
    }


@app.post("/api/export/preview")
def export_preview(payload: dict = Body(default={})):
    """무엇이 나갈지 먼저 보여준다. 남에게 보내는 파일이라 내용 확인이 필요하다."""
    filters = _export_filters(payload)
    filters["limit"] = min(filters["limit"], 1001)
    rows = exchange.select(**filters)
    if len(rows) > 1000:
        raise HTTPException(400, "한 번에 1,000건까지 확인할 수 있습니다. 태그·기간으로 범위를 좁혀주세요.")
    pack = exchange.build(rows, note=str(payload.get("note") or ""))
    body = exchange.dumps(pack)
    return {
        "count": len(rows),
        "bytes": len(body.encode("utf-8")),
        "filename": exchange.default_filename(len(rows)),
        "default_dir": str(exchange.export_dir()),
        "items": [
            {
                "id": m["id"],
                "title": m["title"],
                "created_at": m["created_at"],
                "updated_at": m["updated_at"],
                "source": m.get("source") or "",
                "body": item["body"],
                "tags": item["tags"],
                "revision": _export_revision(item),
            }
            for m, item in zip(rows, pack["memos"])
        ],
    }


def _export_revision(item: dict) -> str:
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _reviewed_export(payload: dict) -> dict:
    filters = _export_filters(payload)
    rows = exchange.select(**filters)
    pack = exchange.build(rows, note=str(payload.get("note") or ""))
    revisions = payload.get("revisions")
    if revisions is not None:
        actual = {str(m["id"]): _export_revision(item) for m, item in zip(rows, pack["memos"])}
        if (filters["ids"] is None or not isinstance(revisions, dict)
                or set(revisions) != {str(i) for i in filters["ids"]} or revisions != actual):
            raise HTTPException(409, "선택한 메모가 변경되거나 삭제되었습니다. 미리보기를 다시 확인하세요.")
    if not rows:
        raise HTTPException(400, "내보낼 메모가 없습니다 — 조건을 확인하세요.")
    return pack


@app.post("/api/export")
def export_run(payload: dict = Body(default={})):
    """파일로 저장. 경로를 안 주면 다운로드 폴더에 기본 이름으로 만든다."""
    pack = _reviewed_export(payload)
    target = str(payload.get("path") or "").strip() or exchange.export_dir()
    password = str(payload.get("password") or "")
    try:
        saved = exchange.save(pack, target, password=password)
    except OSError as exc:
        raise HTTPException(400, f"파일을 저장하지 못했습니다: {exc}")
    except exchange.ExchangeError as exc:
        raise HTTPException(400, str(exc))
    return {"path": str(saved), "count": pack["count"], "bytes": saved.stat().st_size,
            "encrypted": bool(password)}


@app.post("/api/export/content")
def export_content(payload: dict = Body(default={})):
    """파일 대신 내용 그대로. 메신저에 붙여넣어 보낼 때 쓴다."""
    pack = _reviewed_export(payload)
    password = str(payload.get("password") or "")
    try:
        content = exchange.dumps(exchange.seal(pack, password))
    except exchange.ExchangeError as exc:
        raise HTTPException(400, str(exc))
    return {
        "content": content,
        "count": pack["count"],
        "filename": exchange.default_filename(pack["count"]),
        "encrypted": bool(password),
    }


@app.post("/api/import/shared/describe")
def shared_describe(payload: dict = Body(default={})):
    """넣기 전에 파일 겉면만 확인 — 언제 만든 몇 건짜리인지."""
    imp = importers.build_shared(
        shared_path=payload.get("path"), shared_content=payload.get("content"),
        shared_password=payload.get("password"),
    )
    if not imp.available():
        raise HTTPException(400, imp.unavailable_reason())
    try:
        return imp.describe()
    except exchange.ExchangeError as exc:
        raise HTTPException(400, str(exc))


def _run_imports(payload: dict, *, dry_run: bool):
    source = payload.get("source", "all")
    files_path = payload.get("path")
    min_chars = int(payload.get("min_chars") or 0)
    opts = {
        "files_path": files_path,
        "shared_path": payload.get("shared_path"),
        "shared_content": payload.get("shared_content"),
        "shared_password": payload.get("shared_password"),
        "evernote_path": payload.get("evernote_path"),
        "evernote_content": payload.get("evernote_content"),
        "onenote_path": payload.get("onenote_path"),
        "onenote_filename": payload.get("onenote_filename"),
        "onenote_content": payload.get("onenote_content"),
        **_redmine_opts(payload.get("redmine") or {}),
        # 미리보기는 Notion 을 새로 읽고, 이어지는 가져오기는 방금 읽은 것을 쓴다(페이지가 많으면 몇 분 걸린다).
        "notion_reuse_preview": not dry_run,
    }
    try:
        opts.update(_notion_opts(payload.get("notion") or {}))
        targets = (
            importers.all_importers(**opts)
            if source == "all"
            else [importers.get_importer(source, **opts)]
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    update_existing = bool(payload.get("update_existing"))
    # 이번에 가져온 것에 붙일 태그. 나중에 '이건 어디서 온 건지' 골라내는 손잡이가 된다.
    extra_tags = []
    for raw in payload.get("tags") or []:
        try:
            extra_tags.append(tags.normalize(str(raw)))
        except tags.TagError as exc:
            raise HTTPException(400, str(exc))

    selected_keys = payload.get("selected_keys")
    if selected_keys is not None and (
        source not in ("shared", "evernote", "onenote") or not isinstance(selected_keys, list)
        or len(selected_keys) > 1000 or any(not isinstance(k, str) for k in selected_keys)
    ):
        raise HTTPException(400, "파일에서 선택한 메모 목록이 올바르지 않습니다.")
    if selected_keys is not None and not payload.get("revision"):
        raise HTTPException(400, "선택 가져오기 전에 미리보기를 확인하세요.")
    results = []
    for imp in targets:
        r = importers.run_import(
            imp, dry_run=dry_run, min_chars=min_chars, update_existing=update_existing,
            extra_tags=extra_tags,
            review=bool(payload.get("review")) and source in ("shared", "evernote", "onenote"),
            selected_keys=selected_keys,
            expected_revision=str(payload.get("revision") or ""),
        )
        lengths = sorted(r.lengths)
        results.append(
            {
                "source": r.source,
                "label": imp.label,
                "available": r.available,
                "path": r.path,
                "found": r.found,
                "importable": r.imported,
                "updated": r.updated,
                "corrected_times": r.corrected_times,
                "unchanged": r.unchanged,
                "skipped_existing": r.skipped_existing,
                "skipped_duplicate": r.skipped_duplicate,
                "skipped_empty": r.skipped_empty,
                "skipped_short": r.skipped_short,
                "error": r.error,
                "samples": r.samples,
                "items": r.items,
                "revision": r.revision,
                "selected": r.selected,
                "warnings": r.warnings,
                "median_chars": lengths[len(lengths) // 2] if lengths else 0,
                "max_chars": lengths[-1] if lengths else 0,
            }
        )
    return {
        "dry_run": dry_run,
        "update_existing": update_existing,
        "tags": extra_tags,
        "results": results,
        "total": sum(r["importable"] for r in results),
        "total_updated": sum(r["updated"] for r in results),
        "total_corrected_times": sum(r["corrected_times"] for r in results),
    }


@app.post("/api/import/preview")
def import_preview(payload: dict = Body(default={})):
    return _run_imports(payload, dry_run=True)


@app.post("/api/import/run")
def import_run(payload: dict = Body(default={})):
    """실제 저장. 보강은 백그라운드 워커가 처리한다(서버는 계속 살아 있으므로)."""
    return _run_imports(payload, dry_run=False)


# --------------------------------------------------------------------------- 문서 파일 업로드


@app.post("/api/import/documents/preview")
async def document_preview(request: Request, filename: str = Query(..., max_length=300)):
    """파일은 스트림으로 제한해 읽고, 파싱은 별도 스레드에서 수행한다. 저장하지 않는다."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > documents.MAX_BYTES:
            raise HTTPException(413, "20MB 이하의 파일을 선택하세요.")
        chunks.append(chunk)
    try:
        return await run_in_threadpool(documents.extract, filename, b"".join(chunks))
    except documents.DocumentError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/import/documents/save")
def document_save(payload: dict = Body(...)):
    try:
        return documents.save(payload.get("filename"), payload.get("parts"))
    except documents.DocumentError as exc:
        raise HTTPException(400, str(exc))


# --------------------------------------------------------------------------- 엑셀 폴더 취합
# 폴더 경로를 받는 API 는 두지 않는다. 브라우저가 고른 폴더 안의 파일을 상대 경로와 함께
# 하나씩 올리고, 서버는 발급한 작업 ID 로만 묶는다. 확정 전 작업은 메모리에만 있다.


def _collection_action(callback, *args, **kwargs):
    try:
        return callback(*args, **kwargs)
    except (excel_collection.JobNotFound, collection_store.NotFound) as exc:
        raise HTTPException(404, str(exc).strip("'\""))
    except collection_store.Conflict as exc:
        raise HTTPException(409, str(exc))
    except excel_collection.CollectionError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/collections/jobs")
def collection_job_create(payload: dict = Body(default={})):
    collection_id = payload.get("collection_id")
    if isinstance(collection_id, int) and not isinstance(collection_id, bool):
        _collection_action(collection_store.get, collection_id)  # 다시 취합할 자료가 남아 있는지 먼저 확인
    job = _collection_action(excel_collection.create_job, payload.get("title") or "", collection_id, payload.get("skipped"))
    return {"id": job.id, "limits": {"files": excel_collection.MAX_FILES, "bytes": excel_collection.MAX_TOTAL_BYTES,
                                     "file_bytes": excel_collection.MAX_FILE_BYTES,
                                     "cells": excel_collection.MAX_TOTAL_CELLS}}


@app.post("/api/collections/jobs/{job_id}/files")
async def collection_job_file(job_id: str, request: Request, path: str = Query(..., max_length=300)):
    job = _collection_action(excel_collection.get_job, job_id)
    _collection_action(excel_collection.clean_path, path)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > excel_collection.MAX_FILE_BYTES:
            # 큰 파일도 '읽지 못한 파일'로 목록에 남긴다. 조용히 건너뛰지 않는다.
            return _collection_action(excel_collection.add_failed, job, path, size,
                                      "20MB 이하의 파일만 취합할 수 있습니다. 파일을 나눠 저장하세요.")
        chunks.append(chunk)
    return await run_in_threadpool(_collection_action, excel_collection.add_file, job, path, b"".join(chunks))


@app.post("/api/collections/jobs/{job_id}/preview")
def collection_job_preview(job_id: str, payload: dict = Body(default={})):
    job = _collection_action(excel_collection.get_job, job_id)
    return _collection_action(excel_collection.analyze, job, payload.get("rules"))


@app.post("/api/collections/jobs/{job_id}/commit")
def collection_job_commit(job_id: str, payload: dict = Body(...)):
    return _collection_action(collection_store.commit, job_id, payload.get("rules"), payload.get("revision"),
                              payload.get("title"), payload.get("tags"))


@app.post("/api/collections/jobs/{job_id}/cancel")
def collection_job_cancel(job_id: str):
    return {"cancelled": excel_collection.cancel_job(job_id)}


@app.get("/api/collections")
def collection_list(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return collection_store.list_collections(limit, offset)


@app.get("/api/collections/{collection_id}")
def collection_get(collection_id: int):
    return _collection_action(collection_store.get, collection_id)


@app.delete("/api/collections/{collection_id}")
def collection_delete(collection_id: int):
    out = _collection_action(collection_store.delete, collection_id)
    collection_analysis.forget(collection_id)
    return out


@app.get("/api/collections/{collection_id}/versions/{version}")
def collection_summary(collection_id: int, version: int, group_by: str | None = None, measure: str | None = None):
    return _collection_action(collection_analysis.summary, collection_id, version, group_by, measure)


@app.get("/api/collections/{collection_id}/versions/{version}/rows")
def collection_rows(collection_id: int, version: int, offset: int = Query(0, ge=0),
                    limit: int = Query(50, ge=1, le=200), excluded: bool = False):
    return _collection_action(collection_analysis.rows_page, collection_id, version, offset, limit, excluded=excluded)


@app.get("/api/collections/{collection_id}/versions/{version}/export")
def collection_export(collection_id: int, version: int, group_by: str | None = None, measure: str | None = None):
    data, name = _collection_action(collection_analysis.export_xlsx, collection_id, version, group_by, measure)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=\"collection.xlsx\"; filename*=UTF-8''{quote(name)}"})


# --------------------------------------------------------------------------- 설정


def _mobile_url(value) -> str:
    """휴대폰 앱 주소. 설치·오프라인 실행은 HTTPS 에서만 되므로 https 주소만 받는다."""
    url = str(value).strip()
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or len(url) > 300
            or any(ch.isspace() or ord(ch) < 32 for ch in url) or parts.username or parts.password):
        raise HTTPException(400, "휴대폰 앱 주소는 https:// 로 시작하는 웹 주소여야 합니다.")
    return url


@app.get("/api/settings")
def read_settings():
    return settings.public_view()


@app.put("/api/settings")
def write_settings(payload: dict = Body(...)):
    values = payload.get("values") or {}
    unknown = [k for k in values if k not in settings.SCHEMA]
    if unknown:
        raise HTTPException(400, f"알 수 없는 설정: {', '.join(unknown)}")
    if "llm.provider" in values and values["llm.provider"] not in providers.SPECS:
        raise HTTPException(400, f"알 수 없는 프로바이더: {values['llm.provider']}")
    if values.get("stt.engine") and values["stt.engine"] not in stt.ENGINES:
        raise HTTPException(400, f"알 수 없는 음성 인식 엔진: {values['stt.engine']}")
    if values.get("stt.gemini.transport") and values["stt.gemini.transport"] not in ("basic", "live"):
        raise HTTPException(400, "Gemini 전송 방식은 기본 또는 실시간 중에서 선택하세요.")
    if values.get("stt.local.model") and values["stt.local.model"] not in stt.LOCAL_MODELS:
        raise HTTPException(400, f"알 수 없는 음성 인식 모델: {values['stt.local.model']}")
    if values.get("mobile.url"):
        values["mobile.url"] = _mobile_url(values["mobile.url"])
    if "ui.theme" in values and values["ui.theme"] not in ("", None, *settings.THEMES):
        raise HTTPException(400, "화면 테마는 화이트(light) 또는 다크(dark) 중에서 고르세요.")
    settings.set_many(values)
    llm.reset()  # 캐시된 어댑터를 버려야 새 설정이 즉시 반영된다
    return settings.public_view()


@app.delete("/api/settings/ai-connections")
def reset_ai_connections():
    settings.reset_ai_connections()
    llm.reset()
    return {"ok": True}


@app.get("/api/providers")
def list_providers():
    return {
        "active": settings.provider_name(),
        "providers": [
            {**s, "ready": settings.provider_ready(s["name"])} for s in providers.public_specs()
        ],
    }


@app.get("/api/providers/{name}/models")
def provider_models(name: str, base_url: str | None = None, api_key: str | None = None):
    """서버에 실제로 설치·제공되는 모델 목록.

    하드코딩한 후보는 금방 틀린다 — 특히 Ollama 는 사용자가 받은 모델만 있다.
    조회에 실패하면 정적 후보로 되돌아간다.
    """
    try:
        spec = providers.spec(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    cfg = settings.provider_config(name)
    if base_url:
        cfg["base_url"] = base_url
    if api_key:
        cfg["api_key"] = api_key
    try:
        live = providers.build(name, cfg).list_models()
    except Exception:
        live = []
    return {"models": live or spec.model_choices, "live": bool(live)}


@app.post("/api/settings/test")
def test_llm(payload: dict = Body(default={})):
    """저장하기 전의 입력값으로도 테스트할 수 있다 — 잘못된 키를 커밋하지 않도록."""
    overrides = {k: payload.get(k) for k in ("api_key", "model", "base_url") if payload.get(k)}
    return llm.test_connection(payload.get("provider"), overrides)


# --------------------------------------------------------------------------- 음성 입력


@app.get("/api/stt/status")
def stt_status():
    return stt.status()


@app.post("/api/stt/live/test")
async def stt_live_test(payload: dict = Body(default={})):
    try:
        async with stt_live.connection(payload.get("api_key") or ""):
            return {"ok": True, "message": "Gemini Live WebSocket 연결을 확인했습니다."}
    except stt.SttError as exc:
        return {"ok": False, "message": str(exc)}


@app.websocket("/api/stt/live")
async def stt_live_session(socket: WebSocket):
    origin = socket.headers.get("origin", "")
    scheme = "https" if socket.url.scheme == "wss" else "http"
    if origin != f"{scheme}://{socket.headers.get('host')}":
        await socket.close(code=1008)
        return
    await socket.accept()
    try:
        if stt.engine_name() != "gemini" or stt.gemini_transport() != "live":
            raise stt.SttError("설정에서 Gemini 실시간 WebSocket 방식을 선택하세요.")
        async with stt_live.connection() as cloud:
            await stt_live.relay(socket, cloud)
    except WebSocketDisconnect:
        return
    except stt.SttError as exc:
        with suppress(WebSocketDisconnect):
            await socket.send_json({"error": str(exc)})
    finally:
        with suppress(RuntimeError, WebSocketDisconnect):
            await socket.close()


@app.post("/api/stt/download")
def stt_download(payload: dict = Body(default={})):
    try:
        stt.start_download(payload.get("model") or None)
    except stt.SttError as exc:
        raise HTTPException(400, str(exc))
    return stt.status()


@app.post("/api/stt/prepare")
def stt_prepare():
    """녹음 시작 신호. 말하는 동안 로컬 모델을 미리 올려 둔다."""
    stt.prepare()
    return {"ok": True}


@app.post("/api/stt/transcribe")
async def stt_transcribe(request: Request, partial: bool = False):
    """16kHz 모노 WAV 한 구간을 받아 글로 옮긴다. 저장하지 않는다 — 입력칸에 넣는 건 화면이 한다.

    partial=1 은 말하는 도중 보여 줄 초안(빠르게), 아니면 쉼에서 확정하는 본문(정확하게).
    """
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > stt.MAX_BYTES:
            raise HTTPException(413, f"녹음은 한 번에 {stt.MAX_SECONDS // 60}분까지 옮길 수 있습니다.")
        chunks.append(chunk)
    try:
        return await run_in_threadpool(lambda: stt.transcribe(b"".join(chunks), partial=partial))
    except stt.SttError as exc:
        raise HTTPException(400, str(exc))
    except providers.ProviderError as exc:
        raise HTTPException(502, f"Gemini 음성 변환 실패: {exc}")
    except Exception as exc:
        log.exception("음성 변환 실패")
        raise HTTPException(500, f"음성 변환 실패: {type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- 생성


@app.get("/api/generate/formats")
def generate_formats():
    return {
        "formats": [{"key": k, **v} for k, v in generate.FORMATS.items()],
        "llm_ready": llm.available(),
        "provider": llm.current_label(),
        "periods": workflows.PERIODS,
    }


@app.post("/api/generate/plan")
def generate_plan(payload: dict = Body(...)):
    """지시사항 → 검색 질의 + 근거 + 프롬프트. 생성은 하지 않는다."""
    instruction = (payload.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(400, "instruction 이 필요합니다.")
    return _generate_request(payload, instruction)


def _generate_request(payload: dict, instruction: str, *, run: bool = False):
    options = dict(
        queries=payload.get("queries") or None,
        budget_tokens=payload.get("budget"),
        fmt=payload.get("format", "auto"),
        tag=payload.get("tag"),
        tags=[str(t) for t in (payload.get("tags") or [])],
        person=payload.get("person"),
        since=payload.get("since"),
        until=payload.get("until"),
        memo_ids=_memo_ids(payload.get("memo_ids")),
        source_revisions=payload.get("source_revisions"),
        feed_query=payload.get("feed_query"),
        period=payload.get("period"),
        collection=payload.get("collection"),
    )
    try:
        prompt_only = payload.get("prompt_only") is True
        if run:
            result = generate.generate(instruction, prompt_only=prompt_only, effort=payload.get("effort"), **options)
            if result.get("output"):
                saved = ai_history.create(result)
                result.update({key: saved[key] for key in ("history_id", "version", "latest_version", "draft_body", "memo_id", "versions")})
            return result
        plan = generate.build_pack(instruction, use_llm_queries=not prompt_only, **options)
        if prompt_only:
            plan["prompt"] = generate.standalone_prompt(plan)
        return plan
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/generate")
def do_generate(payload: dict = Body(...)):
    instruction = (payload.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(400, "instruction 이 필요합니다.")
    return _generate_request(payload, instruction, run=True)


@app.get("/api/generate/memos")
def generation_candidates(
    q: str = "", limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0, le=10000),
    tag: str | None = None, tag_csv: str | None = Query(None, alias="tags"),
    person: str | None = None, since: str | None = None, until: str | None = None,
    period: str | None = None,
):
    if period is not None:
        try:
            since, until = workflows.period_bounds(period, since, until)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    scope = dict(tag=tag, tags=_csv(tag_csv), person=person, since=since, until=until)
    if q.strip():
        rows = search.search(q, limit=offset + limit + 1, **scope)[offset:]
    else:
        rows = store.list_memos(limit=limit + 1, offset=offset, **scope)
    return {"items": [generate.candidate(store.get_memo(m["id"])) for m in rows[:limit]], "has_more": len(rows) > limit}


@app.get("/api/tags/choices")
@app.get("/api/generate/tags")
def tag_filter_choices():
    return {"items": tags.filter_choices()}


def _workflow_action(callback, *args, **kwargs):
    try:
        return callback(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'"))
    except workflows.Conflict as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/generate/workflows")
def workflow_list():
    return {"items": workflows.all_workflows()}


@app.post("/api/generate/workflows")
def workflow_create(payload: dict = Body(...)):
    return _workflow_action(workflows.save, payload)


@app.post("/api/generate/workflows/preview")
def workflow_preview(payload: dict = Body(...)):
    return _workflow_action(workflows.preview, payload.get("content"))


@app.post("/api/generate/workflows/export")
def workflow_export(payload: dict = Body(...)):
    return _workflow_action(workflows.export, payload)


@app.get("/api/generate/workflows/{workflow_id}")
def workflow_get(workflow_id: int):
    return _workflow_action(workflows.get, workflow_id)


@app.put("/api/generate/workflows/{workflow_id}")
def workflow_update(workflow_id: int, payload: dict = Body(...)):
    return _workflow_action(workflows.save, payload.get("settings"), workflow_id, payload.get("version"))


@app.delete("/api/generate/workflows/{workflow_id}")
def workflow_delete(workflow_id: int, version: int = Query(..., ge=1)):
    return _workflow_action(workflows.delete, workflow_id, version)


@app.get("/api/generate/history")
def generation_history(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), q: str = ""):
    return ai_history.list_results(limit, offset, q)


def _history_action(callback, *args, **kwargs):
    try:
        return callback(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'"))
    except ai_history.Conflict as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/generate/history/{result_id}")
def generation_result(result_id: int, version: int | None = Query(None, ge=1)):
    return _history_action(ai_history.get, result_id, version)


@app.put("/api/generate/history/{result_id}/draft")
def generation_draft(result_id: int, payload: dict = Body(...)):
    return _history_action(ai_history.save_draft, result_id, payload.get("version"), payload.get("body"))


@app.post("/api/generate/history/{result_id}/save")
def generation_save(result_id: int, payload: dict = Body(...)):
    return _history_action(ai_history.commit, result_id, payload.get("version"), payload.get("body"))


@app.post("/api/generate/history/{result_id}/restore")
def generation_restore(result_id: int, payload: dict = Body(...)):
    target = payload.get("target_version")
    if not isinstance(target, int) or isinstance(target, bool) or target < 1:
        raise HTTPException(400, "되돌릴 내용을 선택하세요.")
    return _history_action(ai_history.restore, result_id, payload.get("version"), target)


@app.post("/api/generate/history/{result_id}/memo")
def generation_memo(result_id: int, payload: dict = Body(...)):
    return _history_action(ai_history.save_as_memo, result_id, payload.get("version"))


@app.post("/api/generate/history/{result_id}/refine")
def generation_refine(result_id: int, payload: dict = Body(...)):
    request = payload.get("request")
    if not isinstance(request, str) or not request.strip() or len(request) > 2000:
        raise HTTPException(400, "바꾸고 싶은 내용을 2,000자 이내로 적어주세요.")
    # Save a manually edited baseline first. A failed provider call cannot erase it.
    previous = _history_action(ai_history.commit, result_id, payload.get("version"), payload.get("body"))
    result = generate.refine(previous, previous["output"], request.strip())
    if not result.get("output"):
        return {**previous, "refine_error": result.get("reason") or "빈 결과를 받았습니다. 다시 시도하세요."}
    try:
        ai_history.check_body(result["output"])
    except ValueError:
        return {**previous, "refine_error": "다듬은 결과를 저장할 수 없습니다. 더 짧게 요청하거나 다시 시도하세요."}
    updated = {**previous, "provider": result.get("provider", previous.get("provider"))}
    return _history_action(ai_history.commit, result_id, previous["version"], result["output"],
                           kind="refined", pack=updated, request=request.strip())


# --------------------------------------------------------------------------- 시스템


@app.get("/api/stats")
def get_stats():
    s = store.stats()
    s["queue"] = store.queue_size()
    return s


@app.post("/api/reindex")
def reindex(payload: dict = Body(default={})):
    n = store.reindex_all() if payload.get("all") else store.reindex_pending()
    return {"queued": n}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    def index():
        # 고른 테마를 첫 줄에 박아 보낸다. 스크립트가 돌기 전 첫 화면부터 그 색으로 그려져 깜빡이지 않는다.
        # 고르지 않았으면 그대로 보내고, 페이지 첫머리 스크립트가 Windows 설정을 따라 정한다.
        page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        chosen = settings.theme()
        if chosen:
            page = page.replace('<html lang="ko">',
                                f'<html lang="ko" data-theme-choice="{chosen}" data-theme="{chosen}">', 1)
        return Response(page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})
