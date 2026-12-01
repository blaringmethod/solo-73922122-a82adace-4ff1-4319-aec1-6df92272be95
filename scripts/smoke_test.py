"""端到端冒烟脚本：对运行中的服务依次走一遍
登记 → 公布/撤下 → 认领补报 → 资格核对 → 交还 → 收回重开 →
新一轮认领 → 再次交还 → 迟到重报 → 重复收回幂等。

用法：
    python scripts/smoke_test.py [base_url]
默认 http://127.0.0.1:8000
"""
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
ok = "[OK]"
fail = "[FAIL]"


def check(name, cond, detail=""):
    print(f"{ok if cond else fail} {name} {detail}")
    if not cond:
        sys.exit(1)


def main() -> None:
    c = httpx.Client(base_url=BASE, timeout=10)

    r = c.get("/health")
    check("健康检查", r.status_code == 200 and r.json()["status"] == "ok")

    # 1. 登记失物（4 类特征）
    r = c.post("/items", json={
        "description": "黑色双肩包",
        "features": [
            {"category": "color", "value": "black"},
            {"category": "brand", "value": "decathlon"},
            {"category": "card", "value": "library-7788"},
            {"category": "scratch", "value": "left-strap"},
        ],
    })
    check("登记失物（第 1 轮开放中）",
          r.status_code == 201 and r.json()["round"] == 1
          and r.json()["is_open_for_claims"] is True)
    item_id = r.json()["id"]
    print(f"     item_id={item_id}")

    # 2. 公布 color 后撤下；公告清空，但 ever_published 保持 1
    r = c.post(f"/items/{item_id}/publish",
               json={"category": "color", "value": "black"})
    check("公布 color", r.status_code == 200)
    r = c.post(f"/items/{item_id}/unpublish",
               json={"category": "color", "value": "black"})
    color = next(f for f in r.json()["all_features"] if f["category"] == "color")
    check("撤下后 is_public=0 且 ever_published=1",
          (not color["is_public"]) and color["ever_published"])

    # 3. 认领：先报已公开的 color + 1 类未公开 → 不合格
    r = c.post(f"/items/{item_id}/claims", json={
        "claimant": "张三", "contact": "13800000000",
        "features": [
            {"category": "color", "value": "black"},
            {"category": "brand", "value": "decathlon"},
        ],
    })
    check("创建认领", r.status_code == 201)
    claim_id = r.json()["id"]
    check("仅 1 类未公开答对 → 无资格",
          r.json()["return_eligible"] is False
          and r.json()["matched_never_published"] == 1)

    # 4. 补报第 2 类未公开特征 → 合格
    r = c.post(f"/claims/{claim_id}/features", json={"features": [
        {"category": "card", "value": "library-7788"}
    ]})
    check("补报后 2 类未公开答对 → 有资格",
          r.status_code == 200 and r.json()["return_eligible"] is True)

    # 5. 资格不足的另一份认领带不走
    r = c.post(f"/items/{item_id}/claims", json={
        "claimant": "李四",
        "features": [{"category": "scratch", "value": "right-strap"}],
    })
    other_claim = r.json()["id"]
    r = c.post("/returns", json={"claim_id": other_claim})
    check("资格不足交还被退回(409)且现状不变", r.status_code == 409)
    check("失物仍未交还",
          c.get(f"/items/{item_id}").json()["returned_at"] is None)

    # 6. 合格认领第 1 轮交还成功
    r = c.post("/returns", json={"claim_id": claim_id})
    check("第 1 轮交还成功", r.status_code == 200
          and r.json()["replayed"] is False and r.json()["round"] == 1,
          f"matched={r.json()['matched_count']}")
    return_id = r.json()["return_id"]

    # 7. 同一认领重报 → 原回执
    r = c.post("/returns", json={"claim_id": claim_id})
    check("同一认领重报返回原回执(replayed=true)",
          r.status_code == 200 and r.json()["replayed"] is True
          and r.json()["return_id"] == return_id)

    # 8. 凭原交还号登记收回 → 凭据与重新开放同时生效，进入第 2 轮
    r = c.post("/takebacks", json={"return_id": return_id,
                                   "note": "失物送回车站，重新开放"})
    check("登记收回并重新开放第 2 轮",
          r.status_code == 200 and r.json()["replayed"] is False
          and r.json()["reopened_round"] == 2)
    item = c.get(f"/items/{item_id}").json()
    check("失物已解冻、轮次为 2、历史交还保留原号",
          item["returned_at"] is None and item["round"] == 2
          and item["is_open_for_claims"] is True
          and item["returns"][0]["return_id"] == return_id
          and len(item["takebacks"]) == 1)

    # 9. 旧认领在新一轮被冻结：不能补报、不能办新交还
    r = c.post(f"/claims/{claim_id}/features", json={"features": [
        {"category": "scratch", "value": "left-strap"}]})
    check("旧认领补报被拒(409)", r.status_code == 409)

    # 10. 迟到重报：旧认领重报已办完的交还 → 当时的回执
    r = c.post("/returns", json={"claim_id": claim_id})
    check("迟到重报返回第 1 轮原回执",
          r.status_code == 200 and r.json()["replayed"] is True
          and r.json()["return_id"] == return_id and r.json()["round"] == 1)

    # 11. 同一交还号重复登记收回 → 首次收回记录，不重开
    r = c.post("/takebacks", json={"return_id": return_id})
    check("重复收回幂等(replayed=true)且轮次不变",
          r.status_code == 200 and r.json()["replayed"] is True
          and c.get(f"/items/{item_id}").json()["round"] == 2)

    # 12. 新一轮只受理新认领
    r = c.post(f"/items/{item_id}/claims", json={
        "claimant": "王五",
        "features": [
            {"category": "brand", "value": "decathlon"},
            {"category": "card", "value": "library-7788"},
        ],
    })
    check("第 2 轮新认领合格",
          r.status_code == 201 and r.json()["round"] == 2
          and r.json()["is_current_round"] is True
          and r.json()["return_eligible"] is True)
    new_claim = r.json()["id"]

    # 13. 第 2 轮再次交还成功（与第 1 轮交还并存，新交还号）
    r = c.post("/returns", json={"claim_id": new_claim})
    check("第 2 轮再次交还成功",
          r.status_code == 200 and r.json()["round"] == 2
          and r.json()["return_id"] != return_id)
    second_return_id = r.json()["return_id"]

    # 14. 再次交还之后，旧交还号再登记收回仍只回放首次记录、不重开
    r = c.post("/takebacks", json={"return_id": return_id})
    item = c.get(f"/items/{item_id}").json()
    check("再次交还后旧号重复收回不重开",
          r.status_code == 200 and r.json()["replayed"] is True
          and item["round"] == 2 and item["is_open_for_claims"] is False)

    # 15. 第 2 轮交还号本身可以收回 → 进入第 3 轮
    r = c.post("/takebacks", json={"return_id": second_return_id})
    check("第 2 轮交还可收回并开放第 3 轮",
          r.status_code == 200 and r.json()["replayed"] is False
          and r.json()["reopened_round"] == 3
          and c.get(f"/items/{item_id}").json()["round"] == 3)

    print(f"\n全部冒烟检查通过，item_id={item_id}，"
          f"两次交还号 {return_id}/{second_return_id}，"
          f"可重启服务后复查持久化与重复收回幂等。")


if __name__ == "__main__":
    main()
