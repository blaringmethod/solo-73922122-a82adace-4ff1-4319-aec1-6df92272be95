"""车站失物招领 FastAPI 应用。

业务规则：
1. 保管员可公布/撤下某项特征；一经公开（ever_published=1）永久进入“已公开”，
   撤下也不恢复，已公开类别永久退出认领核对——收回失物重新开放同样不恢复。
2. 一件失物可有多份认领，认领人可多次补报特征（同类别覆盖）。
3. 至少答对两类“从未公开”的特征才具备交还资格。
4. 查询认领只回交还资格，不回具体核对明细；公告只显示当前公开项。
5. 交还时复核最新资格；一件失物一轮只能交还一次；同一认领重报返回原记录，
   退回（冲突）不改变任何现状。
6. 保管员凭原交还号登记收回：收回凭据与重新开放在同一事务内同时生效，
   失物进入下一轮；同一交还号重复登记返回首次收回记录，不重开认领。
7. 新一轮只受理新认领：旧认领不能补报、不能办理新的交还；旧认领重报已办结
   的交还时，仍返回当时的回执（replayed=true）。
8. SQLite 落盘，重启后继续办理；旧库（每件只能交还一次的 v1 结构）自动迁移，
   旧库里已办结的交还同样可以登记收回。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import List

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import JSONResponse

from . import db
from .schemas import (
    AnnouncementView,
    ClaimFeatureIn,
    ClaimFeatureView,
    ClaimIn,
    ClaimView,
    FeatureIn,
    FeatureView,
    ItemDetailView,
    ItemIn,
    ItemView,
    PublicFeatureView,
    ReturnRequest,
    ReturnView,
    TakebackRequest,
    TakebackView,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="车站失物招领 API",
    version="2.0.0",
    description=(
        "失物登记、特征公告、认领补报、资格交还，以及凭原交还号登记收回、"
        "重新开放下一轮认领；SQLite 持久化。"
    ),
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/health", tags=["系统"])
def health():
    return {"status": "ok"}


# ---------- 序列化辅助 ----------

def _feature_view(row: sqlite3.Row) -> FeatureView:
    return FeatureView(
        category=row["category"],
        value=row["value"],
        ever_published=bool(row["ever_published"]),
        is_public=bool(row["is_public"]),
    )


def _public_views(conn: sqlite3.Connection, item_id: int) -> List[PublicFeatureView]:
    return [
        PublicFeatureView(category=r["category"], value=r["value"])
        for r in db.public_feature_rows(conn, item_id)
    ]


def _return_view(row: sqlite3.Row, replayed: bool = False) -> ReturnView:
    return ReturnView(
        return_id=row["id"],
        item_id=row["item_id"],
        claim_id=row["claim_id"],
        claimant=row["claimant"],
        matched_count=row["matched_count"],
        required_count=row["required_count"],
        returned_at=row["returned_at"],
        round=row["round"],
        replayed=replayed,
    )


def _takeback_view(row: sqlite3.Row, reopened_round: int,
                   replayed: bool = False) -> TakebackView:
    return TakebackView(
        takeback_id=row["id"],
        return_id=row["return_id"],
        item_id=row["item_id"],
        taken_back_at=row["taken_back_at"],
        reopened_round=reopened_round,
        note=row["note"],
        replayed=replayed,
    )


def _claim_view(conn: sqlite3.Connection, row: sqlite3.Row) -> ClaimView:
    feats = conn.execute(
        "SELECT category, value FROM claim_features WHERE claim_id = ? ORDER BY category",
        (row["id"],),
    ).fetchall()
    item = conn.execute(
        "SELECT round FROM lost_items WHERE id = ?", (row["item_id"],)
    ).fetchone()
    is_current = item["round"] == row["round"]
    # 资格动态统计只对当前轮认领有办理意义；旧认领保留当时数据视图，
    # 但 is_current_round=false，不能再补报或办理交还。
    matched = db.count_never_published_matches(conn, row["id"])
    return ClaimView(
        id=row["id"],
        item_id=row["item_id"],
        claimant=row["claimant"],
        contact=row["contact"],
        note=row["note"],
        created_at=row["created_at"],
        round=row["round"],
        is_current_round=is_current,
        features=[ClaimFeatureView(category=r["category"], value=r["value"]) for r in feats],
        matched_never_published=matched,
        return_eligible=db.is_eligible(matched) and is_current,
        required_matches=db.REQUIRED_MATCHED_CATEGORIES,
    )


def _item_view(row: sqlite3.Row, public: List[PublicFeatureView]) -> ItemView:
    return ItemView(
        id=row["id"],
        description=row["description"],
        registered_at=row["registered_at"],
        returned_at=row["returned_at"],
        round=row["round"],
        is_open_for_claims=row["returned_at"] is None,
        public_features=public,
    )


def _get_item_or_404(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM lost_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"失物 {item_id} 不存在")
    return row


def _get_feature_or_404(conn: sqlite3.Connection, item_id: int, category: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM features WHERE item_id = ? AND category = ?",
        (item_id, category),
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"失物 {item_id} 没有类别 {category} 的特征",
        )
    return row


def _assert_open(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    """失物必须处于开放（未交还）状态，且在当前轮内才可办理。"""
    item = _get_item_or_404(conn, item_id)
    if item["returned_at"] is not None:
        raise HTTPException(
            status_code=409,
            detail=f"失物 {item_id} 当前轮次已交还，不可再办理；如需重新开放请凭原交还号登记收回",
        )
    return item


# ---------- 失物登记 ----------

@app.post("/items", response_model=ItemDetailView, status_code=status.HTTP_201_CREATED,
          tags=["失物（保管员）"])
def register_item(payload: ItemIn, conn: sqlite3.Connection = Depends(get_conn)):
    cats = [f.category for f in payload.features]
    if len(cats) != len(set(cats)):
        raise HTTPException(status_code=422, detail="同一件失物的特征类别不可重复")
    now = db.utcnow_iso()
    cur = conn.execute(
        "INSERT INTO lost_items (description, registered_at, round) VALUES (?, ?, 1)",
        (payload.description, now),
    )
    item_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO features (item_id, category, value) VALUES (?, ?, ?)",
        [(item_id, f.category, f.value) for f in payload.features],
    )
    conn.commit()
    row = _get_item_or_404(conn, item_id)
    return _detail(conn, row)


def _detail(conn: sqlite3.Connection, row: sqlite3.Row) -> ItemDetailView:
    feats = [
        _feature_view(r)
        for r in conn.execute(
            "SELECT * FROM features WHERE item_id = ? ORDER BY category", (row["id"],)
        ).fetchall()
    ]
    claims = [
        _claim_view(conn, r)
        for r in conn.execute(
            "SELECT * FROM claims WHERE item_id = ? ORDER BY id", (row["id"],)
        ).fetchall()
    ]
    returns = [
        _return_view(r)
        for r in conn.execute(
            "SELECT * FROM returns WHERE item_id = ? ORDER BY id", (row["id"],)
        ).fetchall()
    ]
    takebacks = []
    for r in conn.execute(
        "SELECT * FROM takebacks WHERE item_id = ? ORDER BY id", (row["id"],)
    ).fetchall():
        # 该次收回之后重新开放的轮次 = 收回时旧轮次 + 1
        takebacks.append(_takeback_view(r, reopened_round=_round_of_return(conn, r) + 1))
    base = _item_view(row, _public_views(conn, row["id"]))
    return ItemDetailView(
        id=base.id,
        description=base.description,
        registered_at=base.registered_at,
        returned_at=base.returned_at,
        round=base.round,
        is_open_for_claims=base.is_open_for_claims,
        public_features=base.public_features,
        all_features=feats,
        claims=claims,
        returns=returns,
        takebacks=takebacks,
    )


def _round_of_return(conn: sqlite3.Connection, takeback_row: sqlite3.Row) -> int:
    r = conn.execute(
        "SELECT round FROM returns WHERE id = ?", (takeback_row["return_id"],)
    ).fetchone()
    return int(r["round"]) if r is not None else 0


@app.get("/items", response_model=List[ItemView], tags=["失物（保管员）"])
def list_items(conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute("SELECT * FROM lost_items ORDER BY id").fetchall()
    return [_item_view(r, _public_views(conn, r["id"])) for r in rows]


@app.get("/items/{item_id}", response_model=ItemDetailView, tags=["失物（保管员）"])
def get_item(item_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    return _detail(conn, _get_item_or_404(conn, item_id))


# ---------- 公告：公布 / 撤下 ----------

@app.post("/items/{item_id}/publish", response_model=ItemDetailView, tags=["公告（保管员）"])
def publish_feature(item_id: int, payload: FeatureIn,
                    conn: sqlite3.Connection = Depends(get_conn)):
    _assert_open(conn, item_id)
    row = _get_feature_or_404(conn, item_id, payload.category)
    if row["value"] != payload.value:
        raise HTTPException(
            status_code=422,
            detail=f"类别 {payload.category} 的特征值与登记不符，不能公布",
        )
    # 关键：ever_published 一旦置 1 永不回退（收回重开也不恢复）
    conn.execute(
        "UPDATE features SET ever_published = 1, is_public = 1, "
        "published_at = COALESCE(published_at, ?), unpublished_at = NULL "
        "WHERE item_id = ? AND category = ?",
        (db.utcnow_iso(), item_id, payload.category),
    )
    conn.commit()
    return _detail(conn, _get_item_or_404(conn, item_id))


@app.post("/items/{item_id}/unpublish", response_model=ItemDetailView, tags=["公告（保管员）"])
def unpublish_feature(item_id: int, payload: FeatureIn,
                      conn: sqlite3.Connection = Depends(get_conn)):
    _assert_open(conn, item_id)
    _get_feature_or_404(conn, item_id, payload.category)
    # 只撤当前公开状态；ever_published 保持 1 —— 该类别永久退出核对
    conn.execute(
        "UPDATE features SET is_public = 0, unpublished_at = ? "
        "WHERE item_id = ? AND category = ? AND is_public = 1",
        (db.utcnow_iso(), item_id, payload.category),
    )
    conn.commit()
    return _detail(conn, _get_item_or_404(conn, item_id))


@app.get("/announcements", response_model=List[AnnouncementView], tags=["公告"])
def list_announcements(conn: sqlite3.Connection = Depends(get_conn)):
    """对外公告：只显示当前公开（is_public=1）的特征。"""
    rows = conn.execute("SELECT * FROM lost_items ORDER BY id").fetchall()
    return [
        AnnouncementView(
            id=r["id"],
            description=r["description"],
            registered_at=r["registered_at"],
            returned_at=r["returned_at"],
            public_features=_public_views(conn, r["id"]),
        )
        for r in rows
    ]


# ---------- 认领与补报 ----------

@app.post("/items/{item_id}/claims", response_model=ClaimView,
          status_code=status.HTTP_201_CREATED, tags=["认领"])
def create_claim(item_id: int, payload: ClaimIn,
                 conn: sqlite3.Connection = Depends(get_conn)):
    item = _assert_open(conn, item_id)
    cats = [f.category for f in payload.features]
    if len(cats) != len(set(cats)):
        raise HTTPException(status_code=422, detail="同一认领的特征类别不可重复")
    now = db.utcnow_iso()
    # 新认领一律挂在失物当前轮次
    cur = conn.execute(
        "INSERT INTO claims (item_id, claimant, contact, note, created_at, round) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (item_id, payload.claimant, payload.contact, payload.note, now, item["round"]),
    )
    claim_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO claim_features (claim_id, category, value, updated_at) "
        "VALUES (?, ?, ?, ?)",
        [(claim_id, f.category, f.value, now) for f in payload.features],
    )
    conn.commit()
    row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    return _claim_view(conn, row)


@app.post("/claims/{claim_id}/features", response_model=ClaimView, tags=["认领"])
def supplement_features(claim_id: int, payload: ClaimFeatureIn,
                        conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"认领 {claim_id} 不存在")
    item = _assert_open(conn, row["item_id"])
    # 新一轮只受理新认领：旧认领不能补报
    if row["round"] != item["round"]:
        raise HTTPException(
            status_code=409,
            detail=(
                f"认领 {claim_id} 属于第 {row['round']} 轮，失物现已进入第 "
                f"{item['round']} 轮；旧认领不能补报，请在当前轮重新认领"
            ),
        )
    cats = [f.category for f in payload.features]
    if len(cats) != len(set(cats)):
        raise HTTPException(status_code=422, detail="同次补报的特征类别不可重复")
    now = db.utcnow_iso()
    # 同 (认领, 类别) 覆盖更新，允许认领人修正补报
    conn.executemany(
        "INSERT INTO claim_features (claim_id, category, value, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(claim_id, category) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        [(claim_id, f.category, f.value, now) for f in payload.features],
    )
    conn.commit()
    return _claim_view(conn, row)


@app.get("/items/{item_id}/claims", response_model=List[ClaimView],
         tags=["认领"], summary="查认领（仅给交还资格，不给核对明细）")
def list_claims(item_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    _get_item_or_404(conn, item_id)
    rows = conn.execute(
        "SELECT * FROM claims WHERE item_id = ? ORDER BY id", (item_id,)
    ).fetchall()
    return [_claim_view(conn, r) for r in rows]


# ---------- 交还 ----------

@app.post("/returns", response_model=ReturnView, tags=["交还"],
          summary="办理交还（同一认领重报返回原回执；旧认领只回放历史交还）")
def return_item(payload: ReturnRequest, conn: sqlite3.Connection = Depends(get_conn)):
    # 立即拿写锁，串行化并发交还，保证“一轮最多办成一次交还”
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        claim = conn.execute(
            "SELECT * FROM claims WHERE id = ?", (payload.claim_id,)
        ).fetchone()
        if claim is None:
            conn.rollback()
            raise HTTPException(status_code=404,
                                detail=f"认领 {payload.claim_id} 不存在")
        item_id = claim["item_id"]
        item = conn.execute(
            "SELECT * FROM lost_items WHERE id = ?", (item_id,)
        ).fetchone()

        # 1) 该认领名下已有交还记录（无论后来是否被收回、是否再次交还）：
        #    重报已办完的交还，原认领号仍返回当时的回执，不改变任何现状。
        own_return = conn.execute(
            "SELECT * FROM returns WHERE claim_id = ? ORDER BY id LIMIT 1",
            (payload.claim_id,),
        ).fetchone()
        if own_return is not None:
            conn.rollback()
            body = _return_view(own_return, replayed=True)
            return JSONResponse(status_code=200, content=body.model_dump())

        # 2) 旧认领（非当前轮）且没有历史交还：不能办理新的交还
        if claim["round"] != item["round"]:
            conn.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    f"认领 {payload.claim_id} 属于第 {claim['round']} 轮，"
                    f"失物现已进入第 {item['round']} 轮；旧认领不能办理新的交还，"
                    f"请在当前轮重新认领"
                ),
            )

        # 3) 当前轮已被别的认领交还（尚未收回）：冲突退回，不改现状
        existing = conn.execute(
            "SELECT * FROM returns WHERE item_id = ? AND round = ?",
            (item_id, item["round"]),
        ).fetchone()
        if existing is not None:
            conn.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    f"失物 {item_id} 第 {item['round']} 轮已交还给认领 "
                    f"{existing['claim_id']}，认领 {payload.claim_id} 的交还请求被退回，"
                    f"现状未改变"
                ),
            )

        # 4) 交还时复核最新资格（公布历史可能在认领之后变化）
        matched = db.count_never_published_matches(conn, payload.claim_id)
        if not db.is_eligible(matched):
            conn.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    f"资格不足：答对且从未公开的特征类别为 {matched} 类，"
                    f"至少需要 {db.REQUIRED_MATCHED_CATEGORIES} 类；交还请求退回，现状未改变"
                ),
            )

        now = db.utcnow_iso()
        cur = conn.execute(
            "INSERT INTO returns (item_id, claim_id, matched_count, required_count, "
            "returned_at, claimant, round) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item_id, payload.claim_id, matched,
             db.REQUIRED_MATCHED_CATEGORIES, now, claim["claimant"], item["round"]),
        )
        return_id = cur.lastrowid
        conn.execute(
            "UPDATE lost_items SET returned_at = ?, returned_claim_id = ? WHERE id = ?",
            (now, payload.claim_id, item_id),
        )
        conn.commit()
        return _return_view(
            conn.execute("SELECT * FROM returns WHERE id = ?", (return_id,)).fetchone()
        )
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        raise


# ---------- 收回（凭原交还号登记，重新开放下一轮） ----------

@app.post("/takebacks", response_model=TakebackView, tags=["收回（保管员）"],
          summary="凭原交还号登记收回：收回凭据与重新开放同时生效")
def takeback_item(payload: TakebackRequest, conn: sqlite3.Connection = Depends(get_conn)):
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        record = conn.execute(
            "SELECT * FROM returns WHERE id = ?", (payload.return_id,)
        ).fetchone()
        if record is None:
            conn.rollback()
            raise HTTPException(
                status_code=404,
                detail=f"交还号 {payload.return_id} 不存在，无法登记收回",
            )
        item_id = record["item_id"]

        # 幂等：同一交还号重复登记，返回首次收回记录，
        # 即使后来已经再次交还，也不能重开认领、不改变任何现状。
        prior = conn.execute(
            "SELECT * FROM takebacks WHERE return_id = ?", (payload.return_id,)
        ).fetchone()
        if prior is not None:
            conn.rollback()
            body = _takeback_view(
                prior, reopened_round=record["round"] + 1, replayed=True
            )
            return JSONResponse(status_code=200, content=body.model_dump())

        # 防御性校验：该交还号必须仍是失物当前有效交还（未被后续流程取代）
        item = conn.execute(
            "SELECT * FROM lost_items WHERE id = ?", (item_id,)
        ).fetchone()
        if item["returned_at"] != record["returned_at"] or item["round"] != record["round"]:
            conn.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    f"交还号 {payload.return_id} 不是失物 {item_id} 当前有效交还，"
                    f"不能据此登记收回"
                ),
            )

        # 收回凭据与重新开放在同一事务内同时生效：
        # 写收回记录、解除交还冻结、轮次 +1（旧认领随即全部成为历史认领）
        now = db.utcnow_iso()
        cur = conn.execute(
            "INSERT INTO takebacks (return_id, item_id, taken_back_at, note) "
            "VALUES (?, ?, ?, ?)",
            (payload.return_id, item_id, now, payload.note),
        )
        takeback_id = cur.lastrowid
        conn.execute(
            "UPDATE lost_items SET returned_at = NULL, returned_claim_id = NULL, "
            "round = round + 1 WHERE id = ?",
            (item_id,),
        )
        conn.commit()
        saved = conn.execute(
            "SELECT * FROM takebacks WHERE id = ?", (takeback_id,)
        ).fetchone()
        return _takeback_view(saved, reopened_round=record["round"] + 1)
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        raise
