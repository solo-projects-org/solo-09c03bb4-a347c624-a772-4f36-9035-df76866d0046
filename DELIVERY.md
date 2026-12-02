# 交付说明：分卷 API 与切卷更正

本次在既有「单场试车滞后相关分析」服务（FastAPI + SQLite）上，新增了**分卷登记、
卷级含水率质检只读摘要、切卷时刻更正**三条能力，并保持原有分析接口与全部 32 个旧测试不变。

## 1. 需求与实现对照

| 需求（题面） | 实现 |
| --- | --- |
| 加分卷 API；每场一次登记连续生产的卷号和 UTC 整分钟界点 | `POST /trials/{trial_id}/rolls`，请求体 `rolls:[{roll_id,start_at}]`（按生产顺序）+ `end_at`；服务端校验整分对齐、卷号唯一、起点严格递增、`end_at` 晚于末卷起点；同场重复登记返回 409 `RollSplitExists`。表 `roll_segments` 每场每卷一行，`position` 保序 |
| 卷的时段含起点、不含终点 | 每卷区间 `[start_minute, end_minute)`：末卷终点取 `end_at`，其余卷终点=下一卷 `start_at`（相邻卷共用同一界点）。所有统计 SQL 均为 `minute >= start AND minute < end`；测试用逐分钟独立枚举核对 |
| 质检查卷只读摘要：实测分钟数、缺测分钟数、实测均值 | `GET /trials/{id}/rolls`（全部卷）与 `GET /trials/{id}/rolls/{roll_id}`（单卷）返回 `total_minutes / measured_minutes / missing_minutes / mean_moisture` 等；数据来自物化表 `roll_summary`，不回扫原始读数（有「删光 readings 摘要仍在」的测试） |
| 未录和标缺都计缺测；无实测时均值为空 | `missing_minutes = total_minutes - measured_minutes`，其中 `measured_minutes` 只统计 `series='moisture' AND missing=0 AND value IS NOT NULL` 的分钟；无实测时 `mean_moisture = null`。专项测试覆盖「无行 + missing:true」混合与全空卷 |
| 补录、改值或标缺与所属卷摘要一起生效 | `PUT /trials/{id}/readings` 在原事务内写完读数、重建分析样本/摘要后，调用 `rolls.refresh_roll_summaries` 按当前卷界全量重算各卷摘要并同事务提交；响应新增 `rolls` 字段。单测 monkeypatch 摘要刷新抛错 → 接口 500 且读数与卷摘要全部回滚 |
| 更正切卷填前后卷号、所见时刻、新时刻 | `POST /trials/{id}/roll-corrections`，字段 `front_roll_id / back_roll_id / seen_at / new_at`（Pydantic 整分 UTC 校验） |
| 准备期间同场仍可补改读数和查卷 | 更正为单请求原子操作，不设会话锁/准备态；更正前后 `PUT /readings` 与 `GET /rolls` 始终可用。演示与测试中更正与补改/改值/标缺反复交错 |
| 更正只回读转交时段含水率，按生效前最新读数核算 | 更正路径只调用一次 `Store.roll_moisture_stats(conn, trial, lo, hi)`，区间为 `[min(old,new), max(old,new))` 半开；在 `BEGIN IMMEDIATE` 事务内读取已提交最新读数，对两卷物化摘要做增量（块实测数/和）调整。 instrumentation 测试断言更正时只读这一个窗口、且完全不碰分析用的 `read_raw_window`；交错改值（08:03→9.5、i=57→160）后转交块核算值与最新读数一致 |
| 共同界点和两卷摘要一同更新 | 同一事务内 `move_roll_boundary`（前卷 end、后卷 start 同时改为 new）+ 两行 `roll_summary` upsert + 一条 `roll_corrections` 审计；任一失败整体回滚（有运行时故障回滚测试，返回 500 且界点/摘要/审计均不变） |
| 所见时刻已变 → 退回 | `seen_at != 当前共用界点` → 409 `reason=seen_time_changed`，响应带 `provided_seen_at/current_at`；失败尝试写 rejected 审计 |
| 新时刻不在现行两侧界点之间 → 退回 | 要求 `front.start < new_at < back.end`（两侧界点取库内当前值，会被此前更正移动）；越界或落在侧界点上（产生零长卷）→ 409 `reason=new_time_out_of_range`，带 `left_at/right_at`；前后卷不相邻 → 409 `rolls_not_adjacent`；未知 trial/分卷/卷 → 404 |
| 更正失败仍按已生效卷界供数，已入库补改照常计入 | 所有退回路径在任何写操作之前抛错并回滚；`GET /rolls` 始终读已提交的 `roll_summary`，而读数写入路径本来就同事务刷新卷摘要。交错测试在被拒更正后用独立全量重算比对全部卷摘要 |
| Docker Compose 启动 + 可演示分卷/更正的 API 请求 | `docker-compose.yml`（沿用，构建 `.`、8000 端口、命名卷 `trial-data`、健康检查在 Dockerfile）；新增 `examples/roll_api_curl.sh`（14 个请求的完整 curl 时序，含 3 个预期 409）与带 29 项断言的 `examples/roll_demo.py`；README 新增「分卷与切卷更正（curl 全流程）」章节 |

## 2. 新增/改动文件

- `app/errors.py`（新）：`TrialNotFound/TrialExists` 与分卷异常、`CorrectionRejected(reason, ...)`。
- `app/db.py`（改）：新增 `roll_segments`、`roll_summary`、`roll_corrections` 三表（`CREATE TABLE IF NOT EXISTS`，旧库自动迁移）及对应的 Store 方法（登记、查询、半开区间含水率聚合、界点移动、摘要 upsert、审计读写）。
- `app/rolls.py`（新）：分卷领域逻辑——登记校验与初始摘要、只读查卷、摘要全量刷新、更正算法（两个方向的增量归属、拒绝规则、审计）。
- `app/service.py`（改）：异常改由 `app.errors` 统一导出；`apply_readings` 事务内刷新卷摘要并在响应中返回 `rolls`。
- `app/main.py`（改）：新增 6 个路由与请求/响应模型；`PUT /readings` 响应模型增加 `rolls`。
- `tests/test_rolls.py`（新，30 个测试）：登记/校验/404/409、缺测口径与空均值、读数原子生效与失败回滚、两个更正方向的精确数值、二次更正、三类拒绝、**更正与补录/改值/标缺交错**并逐断言对照独立全量重算、更正只读转交窗口、更正运行时故障回滚。
- `examples/roll_demo.py`（新，可执行）：标准库 HTTP 场景脚本，29 项断言，失败时退出码 1。
- `examples/roll_api_curl.sh`（新，可执行）：纯 curl 演示脚本。
- `README.md`（改）：功能/接口表更新 + 完整分卷更正 curl 教程 + 脚本说明。
- `DELIVERY.md`（本文件，新）。

未改动：`Dockerfile`、`docker-compose.yml`、`requirements*.txt`、原有分析代码与测试
（`app/analytics.py`、`tests/test_api.py`、`tests/test_analytics.py`、`examples/demo.py` 原样可用）。

## 3. 验证结果（均在本机实跑）

环境：Debian 12、Python 3.11.2（系统无 pip/docker，已在 `/tmp/roll-venv` 用 get-pip 建虚拟环境并按
`requirements-dev.txt` 安装锁定依赖：fastapi 0.165.0 / pytest 8.4.2 / httpx 0.29.0）。

### 3.1 自动化测试

```
$ /tmp/roll-venv/bin/python -m pytest
62 passed, 1 warning in 3.61s
```

其中原有用例 32 个全部仍通过，新增 `tests/test_rolls.py` 30 个全部通过。
关键用例：

- `test_interleaved_correction_with_backfill_edit_and_missing`：
  登记 3 卷 → 初始读数故意缺 70/130 两分钟 → 补录 70、改 i=10、标缺 i=20 →
  更正 C1（08:00 基准下 60→55，front_to_back）→ 改 i=57、标 i=150、补录 i=130 →
  旧所见时刻更正被 409 退回 → 按新所见 55 做 C2（→62，back_to_front，转交块核算和=1109，
  含交错改值 160）→ 把 i=57 标缺；每一步都用独立 SQL 全量重算比对三卷摘要；
  审计状态序列为 `applied, rejected, applied`。
- `test_correction_only_reads_transferred_interval`：插桩 Store 断言更正期间
  `roll_moisture_stats` 仅以 `(minute(55), minute(60))` 调用一次。
- `test_correction_runtime_failure_rolls_back_boundary_and_summaries`：注入摘要写故障 → 500，
  界点/摘要/审计保持改前。

### 3.2 真实 HTTP 服务实测（与容器相同的启动命令）

```
$ DB_PATH=/tmp/roll-verify/final.db \
  /tmp/roll-venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- `python3 examples/roll_demo.py http://127.0.0.1:8000` → 退出码 0，
  **`29/29 checks passed — ALL DEMO CHECKS PASSED`**。
  实测关键数值（紧凑三卷场景，时间 2026-01-02 UTC）：
  - 登记后空卷：`measured=0, missing=4, mean=null`；重复登记 409。
  - 维护后更正前 R1 `[08:00,08:04)`：4 实测 0 缺测，均值 7.375；
    R2 `[08:04,08:08)`：4/0，均值 7.15；R3：3 实测 1 缺测（08:09 标缺），均值 5.166666666667。
  - 更正 `seen=08:04 new=08:02`：转交块 `[08:02,08:04)` 2 分钟、实测和 17.0、方向
    `front_to_back`；R1 变为 `[08:00,08:02)` 均值 **6.25**，R2 变为 `[08:02,08:08)`
    6 实测均值 **7.6**（高值 8.0/9.0 不再错算在 R1）。
  - 更正后交错改 08:03→9.5、标 08:05 缺：R2 为 5 实测 1 缺测、均值 **7.8**，证明补改按新卷界归属。
  - 三个退回均为 409 且 reason 正确：`seen_time_changed`（current=08:02）、
    `new_time_out_of_range`（R2/R3 的现行两侧界点为 08:02 与 08:12，new=08:01 被拒）、
    `rolls_not_adjacent`；退回后界点不变，审计含 1 applied + 3 rejected。
- `bash examples/roll_api_curl.sh http://127.0.0.1:8000` → 退出码 0，共 14 个响应：
  5×201（建档+登记）、9×200、3×409，与脚本预期完全一致；日志见 `/tmp/roll-verify/final_curl.log`。
- 旧演示 `python3 examples/demo.py` → 退出码 0：90 个共用样本，蒸汽 08:23 标缺后样本数 86，
  最强滞后 lag=2、r=0.9966，原分析链路未受影响。
- 服务端日志统计：`200×21, 201×5, 404×1（旧 demo 首次 GET 不存在的 trial，属正常建前探测）,
  409×7`，**0 条 Traceback / 500**。

最后一次微调（noop 更正不再重写摘要时间戳）后，在全新数据库上用最终代码原样复核：
`pytest` → **62 passed**；重启 uvicorn 后 `examples/roll_demo.py` → **29/29 passed**；
`examples/roll_api_curl.sh` → 14 个响应（2×201、9×200、3×409），服务日志 0 Traceback。
验证用的临时虚拟环境、数据库与日志均在 `/tmp/roll-verify`、`/tmp/roll-venv`，不在交付目录内。

## 4. Docker Compose 启动

`docker-compose.yml` 与 `Dockerfile` 沿用既有配置（`docker compose up --build -d` 后
`http://127.0.0.1:8000/health`，数据在命名卷 `trial-data` 的 `/data/trial.db`）；
新表随 `CREATE TABLE IF NOT EXISTS` 在旧库上自动建立，无需迁移脚本。

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
python3 examples/roll_demo.py
bash examples/roll_api_curl.sh
```

**本沙箱限制（如实说明）**：该环境没有 `docker`/`podman` 等容器引擎、没有 `/var/run/docker.sock`，
当前用户无 sudo，因此**未能在此实际执行 `docker compose up --build`**。已做的替代核对：
compose YAML 经解析合法；镜像构建所需的全部锁定依赖已在干净虚拟环境（Python 3.11，
与 Dockerfile 的 3.12-slim 同系列依赖、均有 wheel）中安装成功；并以 Dockerfile 中完全相同的
启动命令 `uvicorn app.main:app --host 0.0.0.0 --port 8000` 实跑了全部功能与演示。
在装有 Docker 的交付环境中可直接按上面命令启动。

## 5. 未完成项 / 已知边界

1. 未在本机真正构建/启动 Docker 镜像（沙箱无容器引擎）；容器路径仅完成等价命令级验证。
2. 服务为单进程 SQLite（compose 未设多 worker）；进程内 `RLock` + `BEGIN IMMEDIATE` +
   `busy_timeout` 保证串行写与原子性；若未来横向多副本需换客户端-服务器数据库或加分布式锁。
3. 退回更正的审计行在回滚后用独立事务 best-effort 写入（审计失败不影响 409 语义）；
   更正本身不提供幂等 token，重复提交靠 `seen_at` 乐观检查拦截（第二次必为
   `seen_time_changed`），这正是题面要求的语义。
4. 卷均值输出四舍五入到 12 位小数；增量更正后的浮点和在后续任意一次读数写入时会被
   全量聚合重新锚定（测试均以 `abs=1e-9` 与独立重算比对）。
5. 工作区 git 索引在任务开始时即处于平台归档留下的「基线文件已暂存删除 + 工作树未跟踪」
   状态（见会话初始 gitStatus）；按约定未自行提交 commit，所有改动都在工作树中。
6. 未做鉴权/多租户（题面未要求）；时间统一按 UTC 整分钟处理，不带时区的输入按 UTC 解释
   （与原读数接口一致）。
