# 纸机单场试车：蒸汽流量 / 出纸含水率 滞后相关分析 + 分卷质检与切卷更正

FastAPI + SQLite 服务，用于单场试车（一次建档 = 一个 `trial_id`，即一场连续生产）的分析接口，
并在其上提供**分卷登记、卷级含水率质检摘要、切卷时刻更正**能力。

切卷时刻记错时，边界附近几分钟的含水率会被算到隔壁卷。分卷后每卷按 UTC 整分钟的半开区间
`[起点, 终点)` 归属（**含起点、不含终点**）；切卷更正只回读转交时段的含水率，共同界点与
前后两卷摘要在同一事务内更新。

## 功能

- **建档**：`POST /trials` 设置最大滞后 `max_lag`（1～30 分钟）。
- **读数**：`PUT /trials/{id}/readings` 一次可提交两路分钟读数，同一请求既是补录、改值，也是标缺测（`missing: true`）。
- **配对规则**：含水率时刻 `t` 只有在其自身及前 `1..L` 分钟的蒸汽流量都齐全时入样；同一批样本用于所有滞后档，因此各档共用同一个样本数。
- **分析**：`GET /trials/{id}/analysis` 只读摘要表，返回共用样本数和每档 Pearson 系数；样本数 < 2 或任一列为常量时该档为 `null`。
- **增量回读**：补录 / 改值 / 标缺测时，只回读受改动分钟前后各一小时（`[t-1h, t+1h]`）的原始记录（多分钟改动取窗口并集），据此刷新受影响的入样点，再重算摘要。
- **原子生效**：读数、相关分析摘要、**所属卷的质检摘要**在同一事务内写入；任何步骤失败整体回滚，接口返回 500，库中保留改前的读数和摘要。
- **分卷登记**：`POST /trials/{id}/rolls` 每场一次登记连续生产的卷号与 UTC 整分钟界点；卷时段为 `[start_at, 下一卷 start_at / end_at)`。重复登记返回 409。
- **质检查卷（只读摘要）**：`GET /trials/{id}/rolls` 或 `/rolls/{roll_id}` 返回每卷的 `total_minutes`、`measured_minutes`（实测分钟数）、`missing_minutes`（缺测分钟数）、`mean_moisture`（实测均值）。**未录和标缺都计缺测**；无实测分钟时 `mean_moisture` 为 `null`。
- **切卷更正**：`POST /trials/{id}/roll-corrections` 填前后卷号、所见时刻 `seen_at` 和新时刻 `new_at`。只回读转交时段 `[min(old,new), max(old,new))` 的含水率（按生效前最新读数核算），移动共同界点并一同更新两卷摘要；所见时刻已变、新时刻不在现行两侧界点之间、或前后卷不相邻时退回（409 + 稳定 `reason`），已生效卷界与已入库补改不受影响。更正留审计记录，可经 `GET /trials/{id}/roll-corrections` 查看（含被退回的尝试）。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/trials` | 建档 `{"trial_id": "run-1", "max_lag": 3}`，重复建档返回 409 |
| GET | `/trials/{id}` | 查看档位 |
| PUT | `/trials/{id}/readings` | 提交读数，返回最新分析摘要与本次涉及的全部卷摘要 `rolls` |
| GET | `/trials/{id}/analysis` | 读取相关分析摘要（样本数 + 各档相关系数） |
| POST | `/trials/{id}/rolls` | **每场一次**登记分卷：卷号列表（按生产顺序，各带 `start_at`）+ 末卷 `end_at`；返回各卷摘要，重复登记 409 |
| GET | `/trials/{id}/rolls` | 质检查卷：全部卷的只读摘要（界点 + 实测/缺测分钟数 + 实测均值） |
| GET | `/trials/{id}/rolls/{roll_id}` | 查单个卷的只读摘要；卷不存在 404 |
| POST | `/trials/{id}/roll-corrections` | 更正相邻两卷的共同切卷界点；成功 200，规则不符 409 |
| GET | `/trials/{id}/roll-corrections` | 切卷更正审计记录（applied / rejected） |

读数格式（分钟须对齐到整分，`Z` 或 `+00:00` 均可）：

```json
{
  "steam_flow": [
    {"minute": "2026-01-01T08:00:00Z", "value": 12.3},
    {"minute": "2026-01-01T08:01:00Z", "missing": true}
  ],
  "moisture": [
    {"minute": "2026-01-01T08:00:00Z", "value": 6.1}
  ]
}
```

`value` 与 `missing: true` 二选一；同一请求内同一路同一分钟不可重复。

分析返回：

```json
{
  "trial_id": "run-1",
  "max_lag": 3,
  "sample_count": 86,
  "correlations": [
    {"lag": 0, "pearson": 0.12},
    {"lag": 1, "pearson": 0.68},
    {"lag": 2, "pearson": 0.97},
    {"lag": 3, "pearson": 0.55}
  ],
  "updated_at": "2026-01-01T08:30:00+00:00"
}
```

## 分卷与切卷更正（curl 全流程）

下面的时间均为 UTC 整分钟（`Z` 或 `+00:00` 均可，服务端统一归一为 `+00:00`）。
场景：一场连续生产分三卷，登记的切卷点为 08:04（R1/R2，事后发现真实切卷在 08:02）
和 08:08（R2/R3），整场 08:12 结束。脚本化的完整可运行版本见
[`examples/roll_api_curl.sh`](examples/roll_api_curl.sh)（纯 curl + bash）和带断言的
[`examples/roll_demo.py`](examples/roll_demo.py)（仅标准库，29 项检查）。

### 1. 建档并一次性登记分卷

```bash
curl -s -X POST localhost:8000/trials \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"roll-demo","max_lag":2}'

# 卷时段：R1=[08:00,08:04)，R2=[08:04,08:08)，R3=[08:08,08:12)
# 每卷给 start_at；最后一卷的终点用 end_at。相邻卷共用界点。
curl -s -X POST localhost:8000/trials/roll-demo/rolls \
  -H 'Content-Type: application/json' \
  -d '{
    "rolls": [
      {"roll_id":"R1","start_at":"2026-01-02T08:00:00Z"},
      {"roll_id":"R2","start_at":"2026-01-02T08:04:00Z"},
      {"roll_id":"R3","start_at":"2026-01-02T08:08:00Z"}
    ],
    "end_at":"2026-01-02T08:12:00Z"
  }'
```

返回（201，登记时若已有读数会立即算出摘要；此处尚无读数，均值为 `null`）：

```json
{
  "trial_id": "roll-demo",
  "created_at": "2026-12-02T01:35:00+00:00",
  "rolls": [
    {"roll_id": "R1", "position": 0,
     "start_at": "2026-01-02T08:00:00+00:00", "end_at": "2026-01-02T08:04:00+00:00",
     "total_minutes": 4, "measured_minutes": 0, "missing_minutes": 4,
     "mean_moisture": null, "updated_at": "2026-12-02T01:35:00+00:00"},
    {"roll_id": "R2", "position": 1,
     "start_at": "2026-01-02T08:04:00+00:00", "end_at": "2026-01-02T08:08:00+00:00",
     "total_minutes": 4, "measured_minutes": 0, "missing_minutes": 4,
     "mean_moisture": null, "updated_at": "2026-12-02T01:35:00+00:00"},
    {"roll_id": "R3", "position": 2,
     "start_at": "2026-01-02T08:08:00+00:00", "end_at": "2026-01-02T08:12:00+00:00",
     "total_minutes": 4, "measured_minutes": 0, "missing_minutes": 4,
     "mean_moisture": null, "updated_at": "2026-12-02T01:35:00+00:00"}
  ]
}
```

校验规则：时间必须对齐整分（否则 422）；卷号非空且同场唯一；各 `start_at` 严格递增；
`end_at` 晚于最后一卷起点；同场重复登记 409。

### 2. 读数（补录 / 改值 / 标缺）与卷摘要一起生效

先写一批含水率，其中 08:07、08:11 两分钟**故意不录**；再用一个请求完成改值、标缺和补录：

```bash
curl -s -X PUT localhost:8000/trials/roll-demo/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "moisture": [
      {"minute":"2026-01-02T08:00:00Z","value":6.0},
      {"minute":"2026-01-02T08:01:00Z","value":6.1},
      {"minute":"2026-01-02T08:02:00Z","value":8.0},
      {"minute":"2026-01-02T08:03:00Z","value":9.0},
      {"minute":"2026-01-02T08:04:00Z","value":7.0},
      {"minute":"2026-01-02T08:05:00Z","value":7.1},
      {"minute":"2026-01-02T08:06:00Z","value":7.2},
      {"minute":"2026-01-02T08:08:00Z","value":5.0},
      {"minute":"2026-01-02T08:09:00Z","value":5.1},
      {"minute":"2026-01-02T08:10:00Z","value":5.2}
    ]
  }'

# 交错维护：改 08:01 为 6.5；标 08:09 缺测；补录 08:07=7.3、08:11=5.3
curl -s -X PUT localhost:8000/trials/roll-demo/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "moisture": [
      {"minute":"2026-01-02T08:01:00Z","value":6.5},
      {"minute":"2026-01-02T08:09:00Z","missing":true},
      {"minute":"2026-01-02T08:07:00Z","value":7.3},
      {"minute":"2026-01-02T08:11:00Z","value":5.3}
    ]
  }'
```

`PUT /readings` 的响应在原有分析摘要之外新增 `rolls` 数组，给出**本次提交后各卷的最新摘要**
（与读数同一事务提交）。质检查卷只读物化摘要表：

```bash
curl -s localhost:8000/trials/roll-demo/rolls
curl -s localhost:8000/trials/roll-demo/rolls/R1
```

此时（更正前）R1=[08:00,08:04) 含 4 个分钟桶：08:00=6.0、08:01 已改为 6.5、
08:02=8.0、08:03=9.0，故 `measured_minutes=4, missing_minutes=0, mean_moisture=7.375`；
R3 中 08:09 标缺，故 `measured_minutes=3, missing_minutes=1, mean_moisture=5.166666666667`。

### 3. 更正切卷：前后卷号 + 所见时刻 + 新时刻

操作员当时看到（登记的）R1/R2 界点是 `08:04`，核实真实切卷时刻为 `08:02`：

```bash
curl -s -X POST localhost:8000/trials/roll-demo/roll-corrections \
  -H 'Content-Type: application/json' \
  -d '{
    "front_roll_id": "R1",
    "back_roll_id": "R2",
    "seen_at": "2026-01-02T08:04:00Z",
    "new_at":  "2026-01-02T08:02:00Z"
  }'
```

成功响应（200）关键内容：只回读了转交时段 `[08:02,08:04)`（2 分钟，实测和 17.0），
方向 `front_to_back`（该时段原属 R1，改界后归 R2）；共同界点移到 08:02，两卷摘要一同更新：

```json
{
  "correction_id": 1, "status": "applied",
  "front_roll_id": "R1", "back_roll_id": "R2",
  "seen_at": "2026-01-02T08:04:00+00:00",
  "old_boundary_at": "2026-01-02T08:04:00+00:00",
  "new_at": "2026-01-02T08:02:00+00:00",
  "direction": "front_to_back",
  "transferred": {"start_at": "2026-01-02T08:02:00+00:00",
                  "end_at": "2026-01-02T08:04:00+00:00",
                  "minutes": 2, "measured_minutes": 2,
                  "missing_minutes": 0, "measured_sum": 17.0},
  "front": {"roll_id": "R1", "start_at": "2026-01-02T08:00:00+00:00",
            "end_at": "2026-01-02T08:02:00+00:00",
            "total_minutes": 2, "measured_minutes": 2, "missing_minutes": 0,
            "mean_moisture": 6.25},
  "back":  {"roll_id": "R2", "start_at": "2026-01-02T08:02:00+00:00",
            "end_at": "2026-01-02T08:08:00+00:00",
            "total_minutes": 6, "measured_minutes": 6, "missing_minutes": 0,
            "mean_moisture": 7.6}
}
```

即原本错算在 R1 的 08:02=8.0、08:03=9.0 两分钟（均值 8.5）改归 R2：
R1 均值从 7.375 变为 6.25（只剩 08:00/08:01），R2 均值从 7.15 变为 7.6。
更正前后同场仍可继续补改读数和查卷——例如把已转入 R2 的 08:03 改为 9.5、把 08:05 标缺，
下一次 `GET /rolls` 即在**新卷界**下正确核算（R2 变为实测 5、缺测 1、均值 7.8）。

反向移动（`new_at > seen/old`）时方向为 `back_to_front`，转交块原属后卷、改归前卷；
`new_at == old_boundary` 为 `noop`，只留审计记录。

### 4. 更正被退回的两种（及邻接）情形

退回一律 HTTP 409，响应 `detail` 为带稳定 `reason` 的对象；**不写任何界点/摘要改动**，
失败尝试仍记入审计：

```bash
# (a) 所见时刻已变：08:04 这个旧界点在第一次更正后已是 08:02
curl -s -w '\n[HTTP %{http_code}]\n' -X POST localhost:8000/trials/roll-demo/roll-corrections \
  -H 'Content-Type: application/json' \
  -d '{"front_roll_id":"R1","back_roll_id":"R2","seen_at":"2026-01-02T08:04:00Z","new_at":"2026-01-02T08:05:00Z"}'
# -> 409 {"reason":"seen_time_changed","provided_seen_at":"...08:04...","current_at":"...08:02..."}

# (b) 新时刻不在现行两侧界点之间：对 R2/R3 切卷，其左侧界点已随上一次更正变成 08:02，
#     右侧界点是 R3 终点 08:12；新时刻 08:01 落在区间外
curl -s -w '\n[HTTP %{http_code}]\n' -X POST localhost:8000/trials/roll-demo/roll-corrections \
  -H 'Content-Type: application/json' \
  -d '{"front_roll_id":"R2","back_roll_id":"R3","seen_at":"2026-01-02T08:08:00Z","new_at":"2026-01-02T08:01:00Z"}'
# -> 409 {"reason":"new_time_out_of_range","left_at":"...08:02...","right_at":"...08:12..."}

# (c) 前后卷号不相邻（R1 与 R3 之间隔着 R2）
curl -s -w '\n[HTTP %{http_code}]\n' -X POST localhost:8000/trials/roll-demo/roll-corrections \
  -H 'Content-Type: application/json' \
  -d '{"front_roll_id":"R1","back_roll_id":"R3","seen_at":"2026-01-02T08:00:00Z","new_at":"2026-01-02T08:01:00Z"}'
# -> 409 {"reason":"rolls_not_adjacent"}
```

边界判定使用**当前**库内界点：新界点必须严格位于该前后卷当前跨度
`(front.start_at, back.end_at)` 之内（落在任一侧界点上会产生零长度卷，同样退回）。
未知 trial / 未登记分卷 / 未知卷号为 404。更正失败后服务仍按已生效卷界供数，
此前已入库的补录、改值、标缺照常体现在卷摘要中（读数写入路径与卷摘要同事务）。

审计与最终摘要：

```bash
curl -s localhost:8000/trials/roll-demo/roll-corrections | python3 -m json.tool
curl -s localhost:8000/trials/roll-demo/rolls | python3 -m json.tool
```

一键演示（自动建唯一 trial、跑通上述交错时序并断言 29 项）：

```bash
python3 examples/roll_demo.py http://127.0.0.1:8000
bash examples/roll_api_curl.sh http://127.0.0.1:8000
```

## Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
```

数据库文件保存在命名卷 `trial-data` 中（容器内 `/data/trial.db`），可用 `DB_PATH` 覆盖。

## 试跑请求

`examples/demo.py` 只用标准库：建一个 `L=3` 的场次，回填 90 分钟两路读数，再把某分钟蒸汽标缺测，最后打印分析结果。

```bash
python3 examples/demo.py                      # 默认 http://127.0.0.1:8000
python3 examples/demo.py http://host:8000
```

分卷与更正的演示见上一节「分卷与切卷更正（curl 全流程）」，对应两个脚本：

```bash
python3 examples/roll_demo.py                 # 带 29 项断言的交错时序演示（标准库）
bash examples/roll_api_curl.sh                # 纯 curl 逐步请求，含 3 个预期 409
```

等价的 curl 最小流程：

```bash
curl -s -X POST localhost:8000/trials \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"curl-1","max_lag":2}'

curl -s -X PUT localhost:8000/trials/curl-1/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "steam_flow": [
      {"minute":"2026-01-01T08:00:00Z","value":10.0},
      {"minute":"2026-01-01T08:01:00Z","value":11.0},
      {"minute":"2026-01-01T08:02:00Z","value":12.0},
      {"minute":"2026-01-01T08:03:00Z","value":13.0}
    ],
    "moisture": [
      {"minute":"2026-01-01T08:02:00Z","value":5.0},
      {"minute":"2026-01-01T08:03:00Z","value":6.0}
    ]
  }'

curl -s localhost:8000/trials/curl-1/analysis
```

## 本地测试（不依赖 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
