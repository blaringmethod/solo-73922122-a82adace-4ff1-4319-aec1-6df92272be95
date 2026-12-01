# 车站失物招领 API（FastAPI + SQLite）

车站公布失物线索供失主找来，同时保留部分特征用于认领核对。保管员可公布/撤下特征、
凭原交还号登记收回；失主可提交认领、多次补报特征；系统按“从未公开的特征答对至少两类”
判定交还资格。失物被送回车站后可收回并重新开放下一轮认领，历史交还与认领全程留痕。

## 业务规则

| 规则 | 实现方式 |
| --- | --- |
| 公布/撤下特征由保管员操作 | `POST /items/{id}/publish`、`/unpublish`，撤下只改 `is_public` |
| 一经公开的类别永久退出核对，撤下、收回重开都不恢复 | `features.ever_published` 置 1 后永不回退 |
| 一件失物可有多份认领，可补报特征 | `claims` + `claim_features`，补报按（认领,类别）覆盖 |
| 至少答对两类**从未公开**的特征才有资格 | 动态统计 `ever_published=0` 且类别、值均匹配的特征数，阈值 2 |
| 查认领只给交还资格 | 认领视图只含 `return_eligible`/`matched_never_published`，不含核对明细 |
| 公告只显示当前公开项 | `/announcements` 仅返回 `is_public=1` 的特征 |
| 交还时复核最新资格 | 交还事务内重新统计，资格不足返回 409 退回，不改现状 |
| 一件失物**一轮**最多办成一次交还 | `returns` 上 `UNIQUE(item_id, round)` + `BEGIN IMMEDIATE` 串行化 |
| 凭原交还号登记收回，收回凭据与重新开放**同一事务同时生效** | `POST /takebacks`：写 `takebacks`、解除交还冻结、`round+1` 原子完成 |
| 同一交还号重复登记收回 → 返回首次收回记录，不重开 | `takebacks.return_id UNIQUE`，命中即回放（`replayed=true`），即使后来已再次交还 |
| 旧库已办结的交还也能登记收回 | 启动时自动迁移 v1 库（`returns.item_id UNIQUE` → `UNIQUE(item_id, round)`），原交还号不变 |
| 新一轮只受理新认领 | 新认领写入当前 `round`；旧认领 `is_current_round=false`，补报/新交还一律 409 |
| 旧认领重报已办完的交还 → 当时的回执 | `POST /returns` 先查该认领导名下历史交还，命中即回放原记录（`replayed=true`，原 `return_id`/时间/轮次） |
| 重启后继续办理 | SQLite 文件落盘（Docker 卷 `/data`），启动时建表/迁移幂等执行 |

### 轮次（round）模型

- 失物登记时为第 1 轮；每次登记收回成功后轮次 +1，并立即重新开放认领。
- `claims.round` 记录认领所属轮次；`returns.round` 记录交还所属轮次。
- 失物视图含当前 `round`、`is_open_for_claims`、历次 `returns` 与 `takebacks`。
- 旧认领的 `return_eligible` 恒为 `false`：资格核对结果仍动态可见，但不具备办理效力。

## 目录结构

```
app/            FastAPI 应用（db.py 持久化层/迁移、schemas.py 模型、main.py 接口）
tests/          pytest 端到端测试（21 个用例，含旧库迁移与收回重开）
scripts/smoke_test.py  对运行中服务的冒烟脚本
Dockerfile / docker-compose.yml
```

## Docker Compose 启动

```bash
docker compose up --build -d
# 打开交互文档（Swagger UI），可直接在页面上 Try it out 演示收回与再次交还
open http://localhost:8000/docs
docker compose logs -f
docker compose down                  # 数据保留在卷 lost_found_data 中
```

健康检查：`GET /health`。挂载卷里若为 v1 旧库，服务启动时自动迁移，历史交还号不变。

## 本地直接运行（无 Docker 时）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
# 数据库路径可用环境变量 LOST_AND_FOUND_DB 覆盖，默认 data/lostandfound.db
```

## /docs 试走流程（与 scripts/smoke_test.py 一致）

1. `POST /items` 登记失物，带 4 类特征（color/brand/card/scratch），响应 `round=1`、`is_open_for_claims=true`。
2. `POST /items/{id}/publish` 公布 color；`GET /announcements` 只看到 color。
3. `POST /items/{id}/unpublish` 撤下 color；公告清空，但详情中 `ever_published=true`。
4. `POST /items/{id}/claims` 认领，报 color（已公开，不计）+ brand（1 类）→ 无资格。
5. `POST /claims/{id}/features` 补报 card → 2 类未公开答对 → `return_eligible=true`。
6. `POST /returns` 资格不足的另一份认领 → 409 退回；合格认领 → 200 交还（`round=1`）。
7. 再次 `POST /returns` 同一认领 → 200 且 `replayed=true`，返回原回执。
8. `POST /takebacks` 凭**原交还号**登记收回 → 200，`reopened_round=2`；失物同时解冻开放。
9. 对旧认领 `POST /claims/{id}/features` → 409（旧认领不能补报）。
10. 对旧认领 `POST /returns`（迟到重报）→ 200 `replayed=true`，返回第 1 轮原交还号与原时间。
11. 再次 `POST /takebacks` 同一交还号 → 200 `replayed=true`，返回首次收回记录，轮次不变。
12. `POST /items/{id}/claims` 提交第 2 轮新认领 → `round=2`、合格。
13. `POST /returns` 新认领 → 200 再次交还（新 `return_id`，`round=2`）；`GET /items/{id}` 可见两次交还并存。
14. 此时再对旧交还号 `POST /takebacks` → 仍回放首次收回、不重开；对第 2 轮交还号登记收回 → 开放第 3 轮。

## 测试

```bash
pip install pytest httpx
pytest -q
python scripts/smoke_test.py http://127.0.0.1:8000
```

## 说明与取舍

- 特征比较为类别、值精确匹配（去除首尾空白，大小写敏感）；同一失物/同一认领内类别不可重复。
- 已交还（当前轮冻结中）的失物不接受公布、撤下、认领、补报；登记收回后立即恢复。
- 收回接口带防御性校验：仅当该交还号仍是失物当前有效交还时才登记，否则 409。
- 接口未加鉴权，默认部署在站内可信网络；如需对外暴露，应在反向代理或应用层加保管员认证。
