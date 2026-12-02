# 杆幕 · 露天画屏轻布拉绳弧垂复描

黎桥舞台绘景组的四名道具人员用缩比画屏做离线挂布模拟。实训台的扣点一移，原来写在工单上的描线就可能与新杆位错配；按旧趋势试选的轻布也没有统一比较口径。本后端保留杆位、描线、弧垂预测和复描签审链。模拟数据与阈值服务示范台。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://127.0.0.1:18498/health
curl -fsS http://127.0.0.1:18498/openapi.json
```

网关、FastAPI 和数据库端口 18498、19498、17998。环境文件管理端口、数据库口令、JWT 及 seed；独立 Worker 在 Redis 留心跳。backend/domain 保存业务，backend/migrations 保存模型结果和约束。宿主可配置 DATABASE_URL、REDIS_URL、JWT_SECRET、PROJECT_ID，在 backend 运行 uvicorn main:app 和 python -m core.queue_worker。重复 seed 保留已画基线和签收。许可见 LICENSE。

| 账号 | 演示密码 | 操作 |
|---|---|---|
| admin | admin-hexin-demo | 建画屏及最终独立签发 |
| operator | operator-hexin-demo | 排扣点、画基线、排预测和复描 |
| viewer | viewer-hexin-demo | 查同一排屏的杆位、估计与复描结果 |

用 POST /auth/login 获取 Bearer 凭证。角色处于 core/access.py 与迁移 001，杆位和基线版本约束处于 domain/layouts.py、domain/datums.py 与迁移 010，复查状态见 domain/rechecks.py 和迁移 030。

## 排屏剧本

1. 09:00 查 GET /spans/SPAN-C11 与 GET /fixture-history。模拟布带 115 g，弧垂阈值 24 mm，参考合成量测 231 条。
2. 09:10 POST /spans/SPAN-C11/pegs 提交 left_cm=10、right_cm=190，得到间距 180 cm。向 /baseline 提交 sketch_ref、left_mm、right_mm，模拟水平差超过 4 mm 会拒绝。
3. 09:20 POST /spans/SPAN-C11/forecast 启动梯度提升，通过 GET /jobs/{id} 查看实际布重及两侧试算。该组预测高于平整门槛。
4. 09:30 POST /spans/SPAN-C11/flatness 提交带同一 sketch_ref 的三点 quarter_mm、center_mm、three_quarter_mm。中心 37 mm 时交接被阻断。
5. 09:40 将扣点改到 45 和 145 cm。立刻排新模型或交旧图纸都不行。用新基线重画，重新跑预测和记录 11、15、12 mm。
6. 09:55 管理员 POST /spans/SPAN-C11/handoff 携带新 layout_id 签发。领幕人查 GET /spans/SPAN-C11，两版基线与两个实测状态并存。

## 两跨共用中扣剧本

两跨画屏（示范对 `PAIR-C21`，左跨 `SPAN-C21L`、右跨 `SPAN-C21R`）共用同一根中扣：外扣固定在 10/240 cm，布重均为 115 g，门槛 24 mm，当前中扣 150 cm（左跨 140 cm 预测约 24.83 mm 超标，右跨 90 cm 约 8.61 mm 达标）。中扣是两跨唯一的联动变量，不能按跨各估一次杆距。

1. 操作员 `POST /screen-pairs/PAIR-C21/fit`（别名 `POST /pairs/{code}/fit|plan|joint-fit`）：用**同一次**固定种子 623 的单调梯度提升拟合，对 0..250 cm 内满足两跨杆距 80..200 的每个中扣候选同时打分；在两跨预测弧垂都不超过各自 `flat_limit_mm` 的候选里取距原位最近者。响应含 `found`、`candidate_middle_cm`、两跨 `left/right` 估值与完整候选网格，并落 `pair_fit_plans`。无解时 `found=false`、候选留原位，采纳会被 409 拒绝。
2. 管理员 `POST /screen-pairs` 可自建画屏对（嵌套 `left/right` 规格或 `left_*`/`right_*` 扁平字段，也可引用已存在的 `/spans` 编码），自动生成两跨 revision 1 杆位。
3. 操作员 `POST /screen-pairs/PAIR-C21/adjust`（别名 `adopt|move|peg-adjustments`，或 `/pairs/...`）携带 `plan_id` 与业务 `order_no`（也可用 `Idempotency-Key`/`X-Idempotency-Key` 头或 `idempotency_key` 字段）：同一事务内把两跨一起换到新中扣，各自生成下一 revision 杆位，更新对中扣，旧方案置 `void`、旧 `flatness_checks` 试挂置 `voided`，并写 `peg_adjustment_orders` 回执。重试同一原单返回 200 与原回执（`replayed:true`），不新增杆位；并发同单只入账一次。
4. 换位后两跨分别走既有 `POST /spans/{code}/baseline`（新 `sketch_ref`）、`POST /spans/{code}/forecast`（轮询 `/jobs/{id}`）、`POST /spans/{code}/flatness`（三处读数同段达标且两侧差 ≤7 mm）重新描线试挂。
5. 管理员 `POST /screen-pairs/PAIR-C21/handoff`（别名 `joint-handoff|sign`）核对两跨当前杆位各自的新鲜描线与通过试挂后，在一个事务内写入两条 `layout_handoffs` 与一条 `joint_handoffs`，任一跨不满足即整体 409，不签发。
6. 调扣与联合签发并发提交时，二者先抢 `screen_pairs` 行锁再依次锁两跨行：谁先提交入账谁有效——签发先入账则调扣 409 且原位保留；调扣先入账则旧杆位试挂作废、签发因新杆位缺描线/试挂而 409，需按第 4、5 步重做。
7. `GET /screen-pairs/PAIR-C21`（别名 `/pairs/{code}`、`/board`、`/overview`、`/verify`）一次返回两跨当前杆位、联合拟合估值、`sag_curves` 预测、描线 `sketch_ref`、试挂与作废状态、签发人/时间及联合签发所用的两跨描线；`GET /screen-pairs/{code}/adjustments`、`GET /adjustment-orders/{order_no}`、`GET /joint-handoffs/{order_no}` 可核对原单与回执。

## 拟合口径

将杆位距离、布重分别作为两条单调非减特征训练直方图梯度提升，固定随机种子 623。入参限在训练包络，持久化报告同时保留当前布重及上下 20 g 的邻近试算。移动任一扣点会生成独立杆位与描线外键，旧编号不能用于新版复描。通过的三处读数须满足同段阈值及两侧差不大于 7 mm。两跨共用中扣的选位由 `domain/pairs.py` 的 `joint_fit` 只拟合一次模型、两跨共用同一估计器完成。
