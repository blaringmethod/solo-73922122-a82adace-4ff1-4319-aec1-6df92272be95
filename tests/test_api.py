"""业务规则端到端测试（FastAPI TestClient + 临时 SQLite）。"""
from fastapi.testclient import TestClient


def _register(client: TestClient, features=None):
    payload = {
        "description": "黑色双肩包",
        "features": features
        or [
            {"category": "color", "value": "black"},
            {"category": "brand", "value": "decathlon"},
            {"category": "card", "value": "library-7788"},
            {"category": "scratch", "value": "left-strap"},
        ],
    }
    r = client.post("/items", json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["round"] == 1 and body["is_open_for_claims"] is True
    return body["id"]


# ---------- 登记与公告 ----------

def test_register_and_announcement_only_shows_public(client):
    c, _ = client
    item_id = _register(c)

    # 公告初始无公开特征
    r = c.get("/announcements")
    ann = next(a for a in r.json() if a["id"] == item_id)
    assert ann["public_features"] == []

    # 公布 color
    r = c.post(f"/items/{item_id}/publish",
               json={"category": "color", "value": "black"})
    assert r.status_code == 200
    detail = r.json()
    color = next(f for f in detail["all_features"] if f["category"] == "color")
    assert color["is_public"] is True and color["ever_published"] is True

    # 公告只显示当前公开项
    r = c.get("/announcements")
    ann = next(a for a in r.json() if a["id"] == item_id)
    assert ann["public_features"] == [{"category": "color", "value": "black"}]


def test_publish_wrong_value_rejected(client):
    c, _ = client
    item_id = _register(c)
    r = c.post(f"/items/{item_id}/publish",
               json={"category": "color", "value": "white"})
    assert r.status_code == 422
    detail = c.get(f"/items/{item_id}").json()
    assert all(not f["is_public"] for f in detail["all_features"])


def test_unpublish_keeps_ever_published_and_category_exits_check(client):
    c, _ = client
    item_id = _register(c)
    c.post(f"/items/{item_id}/publish",
           json={"category": "color", "value": "black"})
    r = c.post(f"/items/{item_id}/unpublish",
               json={"category": "color", "value": "black"})
    assert r.status_code == 200
    color = next(f for f in r.json()["all_features"] if f["category"] == "color")
    assert color["is_public"] is False
    assert color["ever_published"] is True  # 撤下也不恢复

    # 公告不再出现该特征
    ann = next(a for a in c.get("/announcements").json() if a["id"] == item_id)
    assert ann["public_features"] == []

    # 即使重新公布，ever_published 仍为 1，该类别永久退出核对
    c.post(f"/items/{item_id}/publish",
           json={"category": "color", "value": "black"})
    color = next(f for f in c.get(f"/items/{item_id}").json()["all_features"]
                 if f["category"] == "color")
    assert color["ever_published"] is True and color["is_public"] is True


# ---------- 认领、补报与资格 ----------

def _claim(c, item_id, features, claimant="张三"):
    r = c.post(f"/items/{item_id}/claims",
               json={"claimant": claimant, "contact": "138", "features": features})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["is_current_round"] is True
    return body["id"]


def test_claim_needs_two_never_published_matches(client):
    c, _ = client
    item_id = _register(c)
    # 公布 color（退出核对）
    c.post(f"/items/{item_id}/publish",
           json={"category": "color", "value": "black"})

    # 答对 color（已公开，不算）+ brand（1 类未公开，答对）→ 不够
    claim_id = _claim(c, item_id, [
        {"category": "color", "value": "black"},
        {"category": "brand", "value": "decathlon"},
    ])
    r = c.get(f"/items/{item_id}/claims")
    claim = next(x for x in r.json() if x["id"] == claim_id)
    assert claim["return_eligible"] is False
    assert claim["matched_never_published"] == 1
    # 查认领只给资格，不给核对明细键
    assert "matched_categories" not in claim

    # 补报第 2 类未公开特征 → 合格
    r = c.post(f"/claims/{claim_id}/features", json={"features": [
        {"category": "card", "value": "library-7788"}
    ]})
    assert r.status_code == 200
    assert r.json()["return_eligible"] is True
    assert r.json()["matched_never_published"] == 2


def test_wrong_feature_value_does_not_count(client):
    c, _ = client
    item_id = _register(c)
    claim_id = _claim(c, item_id, [
        {"category": "brand", "value": "nike"},            # 值错
        {"category": "card", "value": "library-7788"},     # 对
    ])
    claim = next(x for x in c.get(f"/items/{item_id}/claims").json()
                 if x["id"] == claim_id)
    assert claim["matched_never_published"] == 1
    assert claim["return_eligible"] is False

    # 补报覆盖错误的 brand
    r = c.post(f"/claims/{claim_id}/features", json={"features": [
        {"category": "brand", "value": "decathlon"}
    ]})
    assert r.json()["return_eligible"] is True


def test_supplement_same_category_overwrites(client):
    c, _ = client
    item_id = _register(c)
    claim_id = _claim(c, item_id, [{"category": "brand", "value": "nike"}])
    c.post(f"/claims/{claim_id}/features",
           json={"features": [{"category": "brand", "value": "decathlon"}]})
    feats = c.get(f"/items/{item_id}/claims").json()[0]["features"]
    assert feats == [{"category": "brand", "value": "decathlon"}]


def test_publishing_after_claim_revokes_eligibility(client):
    """资格是动态的：认领后公布某类别，该类别立即退出核对。"""
    c, _ = client
    item_id = _register(c)
    claim_id = _claim(c, item_id, [
        {"category": "brand", "value": "decathlon"},
        {"category": "card", "value": "library-7788"},
    ])
    assert c.get(f"/items/{item_id}/claims").json()[0]["return_eligible"] is True

    # 公布其中一类 → 只剩 1 类有效
    c.post(f"/items/{item_id}/publish",
           json={"category": "brand", "value": "decathlon"})
    claim = next(x for x in c.get(f"/items/{item_id}/claims").json()
                 if x["id"] == claim_id)
    assert claim["matched_never_published"] == 1
    assert claim["return_eligible"] is False


# ---------- 交还 ----------

def test_return_success_and_only_once_per_round(client):
    c, _ = client
    item_id = _register(c)
    claim_id = _claim(c, item_id, [
        {"category": "brand", "value": "decathlon"},
        {"category": "card", "value": "library-7788"},
    ])
    # 第二份认领（交还前创建，交还后即使合格也不能再交还）
    other = _claim(c, item_id, [
        {"category": "brand", "value": "decathlon"},
        {"category": "scratch", "value": "left-strap"},
    ], claimant="李四")

    r = c.post("/returns", json={"claim_id": claim_id})
    assert r.status_code == 200
    body = r.json()
    assert body["replayed"] is False
    assert body["matched_count"] == 2
    assert body["required_count"] == 2
    assert body["round"] == 1

    item = c.get(f"/items/{item_id}").json()
    assert item["returned_at"] is not None
    assert item["is_open_for_claims"] is False

    # 已交还的失物不允许新增认领/补报/公布
    r = c.post(f"/items/{item_id}/claims",
               json={"claimant": "王五", "features": []})
    assert r.status_code == 409
    r = c.post("/returns", json={"claim_id": other})
    assert r.status_code == 409
    assert "退回" in r.json()["detail"]


def test_return_rechecks_latest_eligibility(client):
    """交还时复核最新资格：补报合格后交还成功；不合格交还被退回且不改现状。"""
    c, _ = client
    item_id = _register(c)
    claim_id = _claim(c, item_id, [
        {"category": "brand", "value": "decathlon"}
    ])
    # 先不合格 → 退回
    r = c.post("/returns", json={"claim_id": claim_id})
    assert r.status_code == 409
    assert c.get(f"/items/{item_id}").json()["returned_at"] is None

    # 补报合格后交还
    c.post(f"/claims/{claim_id}/features", json={"features": [
        {"category": "card", "value": "library-7788"}
    ]})
    r = c.post("/returns", json={"claim_id": claim_id})
    assert r.status_code == 200 and r.json()["replayed"] is False

    # 同一认领重报 → 原记录，replayed=True
    r2 = c.post("/returns", json={"claim_id": claim_id})
    assert r2.status_code == 200
    assert r2.json()["replayed"] is True
    assert r2.json()["return_id"] == r.json()["return_id"]
    assert r2.json()["returned_at"] == r.json()["returned_at"]


def test_multiple_claims_on_one_item(client):
    c, _ = client
    item_id = _register(c)
    a = _claim(c, item_id, [{"category": "brand", "value": "decathlon"}],
               claimant="甲")
    b = _claim(c, item_id, [
        {"category": "brand", "value": "decathlon"},
        {"category": "card", "value": "library-7788"},
    ], claimant="乙")
    claims = c.get(f"/items/{item_id}/claims").json()
    assert {x["id"] for x in claims} == {a, b}
    eligible = {x["id"]: x["return_eligible"] for x in claims}
    assert eligible == {a: False, b: True}


# ---------- 收回与重新开放（新规则） ----------

def _eligible_claim(c, item_id, claimant):
    return _claim(c, item_id, [
        {"category": "brand", "value": "decathlon"},
        {"category": "card", "value": "library-7788"},
    ], claimant=claimant)


def _return_and_takeback(c, item_id, claimant="张三"):
    """第一轮交还后凭原交还号收回，返回 (原交还号, 收回号)。"""
    claim_id = _eligible_claim(c, item_id, claimant)
    r = c.post("/returns", json={"claim_id": claim_id})
    assert r.status_code == 200 and r.json()["replayed"] is False
    return_id = r.json()["return_id"]
    r = c.post("/takebacks", json={"return_id": return_id})
    assert r.status_code == 200, r.text
    tb = r.json()
    assert tb["replayed"] is False
    assert tb["return_id"] == return_id
    assert tb["reopened_round"] == 2
    return return_id, tb["takeback_id"], claim_id


def test_takeback_reopens_and_old_claims_are_frozen(client):
    """收回凭据与重新开放同时生效；新一轮只受理新认领。"""
    c, _ = client
    item_id = _register(c)
    return_id, _, old_claim = _return_and_takeback(c, item_id)

    # 重新开放：交还冻结解除、轮次 +1
    item = c.get(f"/items/{item_id}").json()
    assert item["returned_at"] is None
    assert item["is_open_for_claims"] is True
    assert item["round"] == 2
    assert len(item["takebacks"]) == 1 and item["takebacks"][0]["return_id"] == return_id
    assert item["returns"][0]["return_id"] == return_id  # 历史交还保留原号

    # 旧认领成为历史认领：不能补报、不能办理新交还
    old = next(x for x in c.get(f"/items/{item_id}/claims").json()
               if x["id"] == old_claim)
    assert old["round"] == 1 and old["is_current_round"] is False
    assert old["return_eligible"] is False

    r = c.post(f"/claims/{old_claim}/features", json={"features": [
        {"category": "scratch", "value": "left-strap"}]})
    assert r.status_code == 409

    # 旧认领导办新交还：已办过的重报回放原回执（另见迟到重报专项用例）
    r = c.post("/returns", json={"claim_id": old_claim})
    assert r.status_code == 200 and r.json()["replayed"] is True
    assert r.json()["return_id"] == return_id and r.json()["round"] == 1


def test_old_claim_without_history_cannot_return_in_new_round(client):
    """旧轮次中从未办成交还的旧认领，新一轮不能办理新的交还。"""
    c, _ = client
    item_id = _register(c)
    # 第 1 轮两份认领：一份合格并交还，另一份只有 1 类特征、未办成
    winner = _eligible_claim(c, item_id, "张三")
    loser = _claim(c, item_id, [{"category": "brand", "value": "decathlon"}],
                   claimant="李四")
    r = c.post("/returns", json={"claim_id": winner})
    assert r.status_code == 200
    c.post("/takebacks", json={"return_id": r.json()["return_id"]})

    #  loser 是旧认领且名下没有历史交还 → 409，不能在第 2 轮办新交还
    r = c.post("/returns", json={"claim_id": loser})
    assert r.status_code == 409
    assert "旧认领不能办理新的交还" in r.json()["detail"]
    assert c.get(f"/items/{item_id}").json()["is_open_for_claims"] is True


def test_takeback_idempotent_even_after_rereturn(client):
    """同一交还号重复登记收回：返回首次收回记录；再次交还后仍不重开。"""
    c, _ = client
    item_id = _register(c)
    return_id, first_takeback_id, _ = _return_and_takeback(c, item_id)

    # 重复登记同一交还号 → 首次收回记录，replayed=true
    r = c.post("/takebacks", json={"return_id": return_id})
    assert r.status_code == 200
    assert r.json()["replayed"] is True
    assert r.json()["takeback_id"] == first_takeback_id
    assert c.get(f"/items/{item_id}").json()["round"] == 2  # 轮次未再加

    # 新一轮认领并再次交还
    new_claim = _eligible_claim(c, item_id, claimant="王五")
    r = c.post("/returns", json={"claim_id": new_claim})
    assert r.status_code == 200
    second_return_id = r.json()["return_id"]
    assert second_return_id != return_id and r.json()["round"] == 2
    assert c.get(f"/items/{item_id}").json()["is_open_for_claims"] is False

    # 即使后来已经再次交还，旧交还号重复收回仍回放首次记录，不重开
    r = c.post("/takebacks", json={"return_id": return_id})
    assert r.status_code == 200
    assert r.json()["replayed"] is True
    assert r.json()["takeback_id"] == first_takeback_id
    item = c.get(f"/items/{item_id}").json()
    assert item["round"] == 2 and item["is_open_for_claims"] is False

    # 第二次交还本身可以正常收回，进入第 3 轮
    r = c.post("/takebacks", json={"return_id": second_return_id})
    assert r.status_code == 200 and r.json()["replayed"] is False
    assert r.json()["reopened_round"] == 3
    item = c.get(f"/items/{item_id}").json()
    assert item["round"] == 3 and item["is_open_for_claims"] is True


def test_new_round_accepts_new_claim_and_rereturn(client):
    """新一轮完整闭环：新认领 → 资格核对 → 再次交还，一轮最多一次。"""
    c, _ = client
    item_id = _register(c)
    # 第 1 轮同时存在两份合格认领
    winner = _eligible_claim(c, item_id, claimant="赵六")
    runner_up = _eligible_claim(c, item_id, claimant="钱七")
    r = c.post("/returns", json={"claim_id": winner})
    assert r.status_code == 200 and r.json()["round"] == 1
    # 一轮最多办成一次交还：同轮另一份合格认领被退回
    r = c.post("/returns", json={"claim_id": runner_up})
    assert r.status_code == 409 and "退回" in r.json()["detail"]
    first_return_id = c.get(f"/items/{item_id}").json()["returns"][0]["return_id"]
    c.post("/takebacks", json={"return_id": first_return_id})

    # 新认领挂第 2 轮
    new_claim = _eligible_claim(c, item_id, claimant="孙八")
    body = c.get(f"/items/{item_id}/claims").json()
    new_view = next(x for x in body if x["id"] == new_claim)
    assert new_view["round"] == 2 and new_view["is_current_round"] is True
    assert new_view["return_eligible"] is True

    # 第 1 轮的落选认领不能在第 2 轮补办交还
    r = c.post("/returns", json={"claim_id": runner_up})
    assert r.status_code == 409

    # 第 2 轮交还成功，与第 1 轮交还并存（原编号不变）
    r = c.post("/returns", json={"claim_id": new_claim})
    assert r.status_code == 200 and r.json()["round"] == 2
    detail = c.get(f"/items/{item_id}").json()
    assert [x["round"] for x in detail["returns"]] == [1, 2]
    assert detail["returned_at"] is not None
    assert detail["is_open_for_claims"] is False


def test_late_replay_of_old_return_returns_original_receipt(client):
    """迟到重报：旧认领重报已办完的交还，返回当时的回执；新轮次不受影响。"""
    c, _ = client
    item_id = _register(c)
    return_id, _, old_claim = _return_and_takeback(c, item_id)

    # 旧认领迟到重报 → 原交还号、原时间、原轮次，replayed=true
    r = c.post("/returns", json={"claim_id": old_claim})
    assert r.status_code == 200
    body = r.json()
    assert body["replayed"] is True
    assert body["return_id"] == return_id
    assert body["round"] == 1
    original = c.get(f"/items/{item_id}").json()["returns"][0]
    assert body["returned_at"] == original["returned_at"]
    # 现状不变：仍在第 2 轮开放中
    assert c.get(f"/items/{item_id}").json()["round"] == 2

    # 新轮次再次交还后，旧认领继续迟到重报，仍是第 1 轮的原回执
    new_claim = _eligible_claim(c, item_id, claimant="孙八")
    c.post("/returns", json={"claim_id": new_claim})
    r = c.post("/returns", json={"claim_id": old_claim})
    assert r.status_code == 200
    assert r.json()["replayed"] is True
    assert r.json()["return_id"] == return_id and r.json()["round"] == 1


def test_ever_published_survives_takeback(client):
    """已经公开过的特征类别即使收回重开也永久退出核对。"""
    c, _ = client
    item_id = _register(c)
    c.post(f"/items/{item_id}/publish",
           json={"category": "color", "value": "black"})
    c.post(f"/items/{item_id}/unpublish",
           json={"category": "color", "value": "black"})
    _return_and_takeback(c, item_id)

    detail = c.get(f"/items/{item_id}").json()
    color = next(f for f in detail["all_features"] if f["category"] == "color")
    assert color["ever_published"] is True and color["is_public"] is False

    # 第 2 轮只答对 color + 1 类未公开 → color 仍不计，资格不足
    claim_id = _claim(c, item_id, [
        {"category": "color", "value": "black"},
        {"category": "brand", "value": "decathlon"},
    ], claimant="周九")
    r = c.post("/returns", json={"claim_id": claim_id})
    assert r.status_code == 409 and "资格不足" in r.json()["detail"]


def test_takeback_unknown_return_404_and_publish_blocked_while_returned(client):
    c, _ = client
    item_id = _register(c)
    # 不存在的交还号
    r = c.post("/takebacks", json={"return_id": 999})
    assert r.status_code == 404

    claim_id = _eligible_claim(c, item_id, "吴十")
    c.post("/returns", json={"claim_id": claim_id})
    # 交还冻结期间公布/撤下仍被拒绝
    r = c.post(f"/items/{item_id}/publish",
               json={"category": "brand", "value": "decathlon"})
    assert r.status_code == 409


# ---------- 持久化、迁移与校验 ----------

def test_data_survives_restart(client, tmp_path, monkeypatch):
    c, db_file = client
    item_id = _register(c)
    c.post(f"/items/{item_id}/publish",
           json={"category": "color", "value": "black"})
    claim_id = _eligible_claim(c, item_id, "张三")
    r = c.post("/returns", json={"claim_id": claim_id})
    return_id = r.json()["return_id"]
    # 收回后进入第 2 轮并产生新认领、再次交还
    c.post("/takebacks", json={"return_id": return_id})
    new_claim = _eligible_claim(c, item_id, "李四")
    c.post("/returns", json={"claim_id": new_claim})

    # 模拟重启：用同一个数据库文件重新初始化连接层
    import importlib
    from app import db as db_mod
    from app import main as main_mod
    monkeypatch.setenv("LOST_AND_FOUND_DB", str(db_file))
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    main_mod.db = db_mod
    from fastapi.testclient import TestClient
    with TestClient(main_mod.app) as c2:
        item = c2.get(f"/items/{item_id}").json()
        assert item["round"] == 2 and item["returned_at"] is not None
        assert len(item["returns"]) == 2 and len(item["takebacks"]) == 1
        color = next(f for f in item["all_features"] if f["category"] == "color")
        assert color["ever_published"] is True
        # 旧认领重报交还仍是第 1 轮原记录
        r = c2.post("/returns", json={"claim_id": claim_id})
        assert r.json()["replayed"] is True
        assert r.json()["return_id"] == return_id and r.json()["round"] == 1
        # 同一交还号重复收回仍幂等
        r = c2.post("/takebacks", json={"return_id": return_id})
        assert r.json()["replayed"] is True


def test_legacy_v1_database_migrates_and_takeback_works(client, tmp_path, monkeypatch):
    """旧库（returns.item_id UNIQUE）启动时迁移，旧交还可登记收回并再次交还。"""
    import sqlite3
    db_file = tmp_path / "legacy.db"
    # 手工搭一个 v1 结构的库并写入一条已办结交还
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE lost_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, description TEXT NOT NULL,
            registered_at TEXT NOT NULL, returned_at TEXT, returned_claim_id INTEGER
        );
        CREATE TABLE features (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL,
            category TEXT NOT NULL, value TEXT NOT NULL,
            ever_published INTEGER NOT NULL DEFAULT 0, is_public INTEGER NOT NULL DEFAULT 0,
            published_at TEXT, unpublished_at TEXT, UNIQUE(item_id, category)
        );
        CREATE TABLE claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL,
            claimant TEXT NOT NULL, contact TEXT, note TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE claim_features (
            id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id INTEGER NOT NULL,
            category TEXT NOT NULL, value TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(claim_id, category)
        );
        CREATE TABLE returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL UNIQUE,
            claim_id INTEGER NOT NULL, matched_count INTEGER NOT NULL,
            required_count INTEGER NOT NULL, returned_at TEXT NOT NULL,
            claimant TEXT NOT NULL
        );
        INSERT INTO lost_items VALUES (1, '旧库失物', '2026-01-01T00:00:00+00:00',
                                       '2026-01-02T00:00:00+00:00', 1);
        INSERT INTO features VALUES
            (1, 1, 'brand', 'decathlon', 0, 0, NULL, NULL),
            (2, 1, 'card', 'library-7788', 0, 0, NULL, NULL);
        INSERT INTO claims VALUES (1, 1, '旧失主', NULL, NULL, '2026-01-01T01:00:00+00:00');
        INSERT INTO claim_features VALUES
            (1, 1, 'brand', 'decathlon', '2026-01-01T01:00:00+00:00'),
            (2, 1, 'card', 'library-7788', '2026-01-01T01:00:00+00:00');
        INSERT INTO returns VALUES (1, 1, 1, 2, 2, '2026-01-02T00:00:00+00:00', '旧失主');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("LOST_AND_FOUND_DB", str(db_file))
    import importlib
    from app import db as db_mod
    from app import main as main_mod
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    main_mod.db = db_mod
    from fastapi.testclient import TestClient
    with TestClient(main_mod.app) as c:
        # 历史数据完整可读，原交还号不变
        item = c.get("/items/1").json()
        assert item["round"] == 1 and item["returns"][0]["return_id"] == 1
        old_claim = item["claims"][0]
        assert old_claim["round"] == 1

        # 旧库里已办结的交还可以登记收回 → 重新开放第 2 轮
        r = c.post("/takebacks", json={"return_id": 1})
        assert r.status_code == 200, r.text
        assert r.json()["replayed"] is False and r.json()["reopened_round"] == 2
        item = c.get("/items/1").json()
        assert item["is_open_for_claims"] is True and item["round"] == 2

        # 旧认领不能办新交还，只能回放原回执
        r = c.post("/returns", json={"claim_id": 1})
        assert r.status_code == 200 and r.json()["replayed"] is True
        assert r.json()["return_id"] == 1

        # 新轮次新认领可以再次交还（UNIQUE(item_id, round) 允许）
        r = c.post("/items/1/claims", json={
            "claimant": "新失主",
            "features": [
                {"category": "brand", "value": "decathlon"},
                {"category": "card", "value": "library-7788"},
            ],
        })
        assert r.status_code == 201
        new_claim = r.json()["id"]
        r = c.post("/returns", json={"claim_id": new_claim})
        assert r.status_code == 200 and r.json()["round"] == 2
        assert c.get("/items/1").json()["is_open_for_claims"] is False


def test_duplicate_category_on_register_rejected(client):
    c, _ = client
    r = c.post("/items", json={
        "description": "包",
        "features": [
            {"category": "color", "value": "black"},
            {"category": "color", "value": "red"},
        ],
    })
    assert r.status_code == 422


def test_404s(client):
    c, _ = client
    assert c.get("/items/999").status_code == 404
    item_id = _register(c)
    assert c.post(f"/items/{item_id}/publish",
                  json={"category": "nope", "value": "x"}).status_code == 404
    assert c.post("/returns", json={"claim_id": 999}).status_code == 404
    assert c.post(
        "/claims/999/features",
        json={"features": [{"category": "a", "value": "b"}]},
    ).status_code == 404
