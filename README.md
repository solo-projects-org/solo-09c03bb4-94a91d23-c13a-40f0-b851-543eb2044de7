# 闸机流水归档后的有限行数汇总供数系统

闸机刷卡流水归档后，数据员需要用**有限行数的汇总**为常用客流查询供数。
本项目用 Flask + SQLite 实现：上传含 **日期、车站、卡片代号** 的刷卡 CSV（每行一次刷卡），
填写**汇总行数上限**与**按日 / 按站 / 按日分站 / 查全量**四种查法的频次，
系统在 8 种汇总产物中枚举选出“总行数不超限、覆盖频次最高”的组合（每种查法只计一次）；
确认提交后汇总写入 SQLite 并原子切换供数范围。网页查询只读取 SQLite 留存的汇总，
给出准确的人次与去重人数，并明确标注哪些查法无法供数。换批试算期间旧批照常可查，
提交失败继续供旧批。

**补卡交接期换卡去重**：数据员可在客流查询页为每个已发布批次登记/撤销「换卡单」
（旧卡 → 新卡 + 含首尾的生效起止日）；登记时按生效台账逐天核对，同一卡出现多个前卡、
多个后卡或换卡链成环即整单退回。查询某日时沿当天有效换卡链用并查集把相连卡号计作同一人，
列出各站与全日去重人数（人次仍按刷卡次数计）；校正只取 SQLite 留存的
`card_counts(granularity='day_station')` 当日分站卡次，没有该留存就明确提示“无法校正”。
内置可试的换卡专项样例（小份流水 + 4 张单据，含有效期交叠链与撤单演练），一键即可走通。

## 一键启动（Docker Compose，推荐）

```bash
# 在项目根目录（含 docker-compose.yml）
docker compose up --build -d
# 查看启动日志 / 健康状态
docker compose logs -f gsb-flow
curl http://127.0.0.1:8000/healthz
```

浏览器打开 <http://127.0.0.1:8000>：

1. 首页可直接点 **“用内置演示样例试算”**（已附 `demo/刷卡样例.csv`，569 行刷卡、7 个日期、5 个车站、78 张卡片，含同卡同日跨站案例）；
   也可上传自己的 CSV，并调整行数上限与四个频次。
2. 在试算结果页核对选中的汇总组合、行数占用、频次得分和每种查法的取数路径，点 **“确认提交并切换供数批次”**。
3. 进入 **客流查询** 页选择批次与查法（按日 / 按站 / 按日分站 / 查全量），可按日期、车站过滤；
   未被本批组合覆盖的查法会显示 **“无法供数”**。
4. **批次留档** 页可查看所有试算/提交/失败批次；历史已提交批次始终可在查询页下拉中选择查询。
5. 体验**换卡去重**：回首页点「用换卡专项样例试算」并提交 → 客流查询页该批次的
   「换卡单登记 / 撤销」卡片点「载入内置换卡样例单据（4 张）」→ 选日期 `2026-11-23`
   勾选「换卡去重校正」，即可看到各站与全日合并人数；撤销 `OLD-C→NEW-C` 单后查 `2026-11-24`
   可核对计数回退（详见下文「换卡去重（补卡交接期）」）。

数据持久化在宿主机 `./data/`（SQLite 库 `data/gsb.db`、上传的试算 CSV 在 `data/uploads/`），
`docker compose down` 不丢数据；加 `-v` 或删除 `./data` 才会清空。

> 端口可用 `GSB_PORT` 或修改 compose 的 `ports` 调整；生产部署请设置环境变量 `GSB_SECRET_KEY`。

## 本地运行（无 Docker 时）

需要 Python 3.11+：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
bash scripts/run_local.sh        # 默认 http://127.0.0.1:8000
# 或：python -m app.web
```

运行自动化测试（24 个用例：跨站去重、换批失败回滚、演示样例对账、换卡单核对/有效期交叠/撤单计数/批次隔离/并发）：

```bash
pip install pytest
python -m pytest tests/ -v
```

重新生成演示样例（固定随机种子，结果可复现）：

```bash
python3 demo/generate_demo.py
```

## CSV 格式

首行表头，必需三列（顺序不限，兼容常见别名）：

| 标准字段 | 支持的表头写法（节选） |
| --- | --- |
| 日期 | `日期`、`刷卡日期`、`交易日期`、`date`、`datetime` 等；值支持 `2026-11-01`、`2026/11/1`、`2026.11.01`、`2026年11月1日`、带时间的日期时间 |
| 车站 | `车站`、`站点`、`车站名称`、`station`、`station_name` 等 |
| 卡片代号 | `卡片代号`、`卡号`、`卡片号`、`card`、`card_id`、`card_no` 等 |

编码自动识别 UTF-8（含 BOM）与 GB18030/GBK（Excel 常见导出）。每行一次刷卡；
同一 `(日期,车站,卡片)` 出现多行即表示该卡在该组内多次刷卡。缺列、空值、无法识别的日期都会在试算时给出带行号的中文错误，不会创建批次。

## 汇总组合模型

8 种候选产物（每种都是落库的汇总表，行数即预算占用）：

| 产物 | 行粒度 | 行数 | 可覆盖查法 |
| --- | --- | --- | --- |
| `agg_day` 按日分组汇总 | 每个日期 | 日期数 | 按日（直读） |
| `agg_station` 按站分组汇总 | 每个车站 | 车站数 | 按站（直读） |
| `agg_day_station` 按日分站分组汇总 | 日期×车站 | 组数 | 按日分站（直读） |
| `agg_full` 全量汇总 | 整批 1 行 | 1 | 查全量（直读） |
| `card_day` 按日卡次明细 | 日期+卡片 | 不同(日,卡)数 | 按日、查全量（合并重去重） |
| `card_station` 按站卡次明细 | 车站+卡片 | 不同(站,卡)数 | 按站、查全量（合并重去重） |
| `card_day_station` 按日分站卡次明细 | 日期+车站+卡片 | 不同(日,站,卡)数 | 四种查法均可向上合并、重新去重 |
| `card_full` 全量卡次明细 | 卡片 | 卡片数 | 查全量 |

优化器枚举全部 `2^8=256` 个子集：剔除 `总行数 > 上限` 的组合；
目标为被覆盖查法的**频次之和**，覆盖取并集（同一查法被多个产物覆盖也只计一次）；
同分依次按“覆盖查法数多 → 占用行数少 → 产物数少 → 固定次序”决胜。
方案中同时记录每个查法实际使用的取数路由（同粒度直读 / 卡次合并 `SUM(cnt)` + `COUNT(DISTINCT card)`）。

**跨站去重**：同一张卡同一天在多个车站刷卡时，分组汇总里各站分别去重；
若查询走卡次明细合并路径，SQL 用 `COUNT(DISTINCT card)` 在合并粒度重新去重，因此按日/按站/全量结果准确。
（分组汇总直读路径的“去重人数”是该组口径；查询页在合计处也提示了跨组不能直接相加。）

## 换卡去重（补卡交接期）

旧卡停用时新卡启用，交接期内两张卡都可能有刷卡记录。系统在客流查询页提供按批次隔离的
换卡单台账与按日链合并校正：

- **换卡单**（SQLite 表 `card_changes`）：`批次 + 旧卡 old_card + 新卡 new_card +
  生效起 start_date + 生效止 end_date + 状态 active/revoked`。日期为 `YYYY-MM-DD`，
  区间**含首尾**、按日判定（`start_date <= 当日 <= end_date`）。
- **登记核对**（`app/card_changes.py::register_orders`，单事务）：把新单与本批次现有
  生效单据合并，对新单覆盖的每一天把单据视为 `旧卡 → 新卡` 有向边并检查：
  1. 同一新卡当天有多个不同旧卡（**多个前卡**）；
  2. 同一旧卡当天指向多个不同新卡（**多个后卡**）；
  3. 有向链成环（含旧卡=新卡自环）。

  任一冲突抛出中文错误，本次登记（含样例批量载入）整体回滚，**原单据沿用不变**。
  核对只读本台账，**不扫描刷卡卡次**；撤销是软撤销（置 `revoked` 并记时间），删边不会制造冲突。
- **按日校正**（`correct_day`）：在同一个只读事务里取当天生效单据与该批次
  `card_counts` 中 `granularity='day_station'` 的当日分站卡次，先对所有边做并查集合并，
  再按“当天有刷卡的卡号”统计每个车站与全日的根节点数。**一次查询的各站与全日数字来自同一份
  单据快照、同一个并查集**；`人次 = SUM(cnt)` 保持刷卡次数口径不变。
- **留存门槛**：校正只使用 `card_counts(day_station)`（日期×车站×卡片的卡次明细）。
  若批次提交时未选 `card_day_station`（例如默认 cap=200 的主演示样例选中的是四个分组汇总），
  校正返回 `available:false / kind:no_detail`，页面显示“无法校正”并给出新试算入口，
  不会用 `agg_groups` 的现成去重数或回查 CSV 代替。
- **并发与隔离**：换卡单按 `batch_id` 隔离；登记用极短的 `BEGIN IMMEDIATE` 写事务，
  核对期间不扫卡次、不持跨批次锁，其他批次仍可登记/撤销，客流查询照常。

### 可试的换卡样例（约 2 分钟走通）

1. 首页点击 **「用换卡专项样例试算（旧卡/新卡交接场景）」**
   （`POST /trial source=change_demo`，使用 `demo/换卡刷卡样例.csv`：16 行刷卡、
   2026-11-23~24、3 个车站、10 张卡；方案显式只选 `card_day_station`，15 行卡次留存）。
2. 在试算结果页点 **「确认提交并切换供数批次」**。
3. 进入客流查询页（已自动选中该批次），在「换卡单登记 / 撤销」卡片点
   **「载入内置换卡样例单据（4 张）」**（读取 `demo/换卡样例.csv`，4 张单全部通过核对），
   页面会跳到 `2026-11-23` 的校正视图。
4. 勾选查询表单里的 **「换卡去重校正」**、日期选 `2026-11-23` 后查询，实测口径：

   | 日期 | 范围 | 人次 | 校正前卡号去重 | 换卡校正后人数 |
   | --- | --- | --- | --- | --- |
   | 2026-11-23 | 全日 | 9 | 7 | **4** |
   | 2026-11-23 | 中心站 | 6 | 5 | **4**（OLD-A≡NEW-A） |
   | 2026-11-23 | 西站 | 2 | 2 | **1**（OLD-B≡MID-B≡NEW-B 交叠链） |
   | 2026-11-24 | 全日 | 7 | 7 | **4** |
   | 2026-11-24 | 中心站 | 5 | 5 | **3**（B 链一段 + OLD-C≡NEW-C） |

   其中 `OLD-B→MID-B` 仅 11-23 有效、`MID-B→NEW-B` 覆盖 11-23~24，体现**有效期交叠**
   带来的按日链差异。
5. 在单据表撤销 **#4 `OLD-C → NEW-C`（仅 2026-11-24 有效）**，再查 `2026-11-24`：
   全日校正人数由 4 回到 **5**、中心站由 3 回到 **4**，人次始终为 7；11-23 不受影响。
6. 可手动试冲突登记：如对 `OLD-A` 再登记 `OLD-A→K01`（区间与 `OLD-A→NEW-A` 交叠），
   页面/API 会退回“当天旧卡 OLD-A 有多个后卡”，且台账与计数不变。

样例文件由 `demo/generate_change_sample.py` 确定性生成，可随时 `python3 demo/generate_change_sample.py` 复现。

## 批次生命周期与切换原子性

- `POST /trial`：保存上传 CSV 到 `data/uploads/<批次码>.csv`，解析、聚合、优化，写入 `batches`（status=`trial`，含参数、统计、方案 JSON）。**不写汇总表、不动供数指针**，旧批照常服务。
- `POST /commit/<id>`：重新解析留存 CSV 重建候选 → 在**单个 SQLite 事务**内写入选中的 `agg_groups/card_counts` 行、批次置 `committed`、更新 `meta.active_batch_id`。三者同时生效或整体回滚；失败时批次置 `failed` 并记录原因，当前供数批次不变。
- 查询（页面与 `/api/query`）只访问 SQLite：按方案路由执行聚合 SQL；未覆盖查法返回 `covered:false`，页面标注“无法供数”。
- 历史 `committed` 批次保留全部汇总行，可通过 `?batch=<id>` 或页面下拉随时查询。

## JSON API

```bash
# 健康检查（含当前供数批次 id）
GET /healthz
# 批次列表（含 trial/failed 与方案）
GET /api/batches
# 查询：batch 可省略（默认当前供数批）；q ∈ day|station|day_station|full；可选 date=YYYY-MM-DD、station=车站名
GET /api/query?batch=1&q=day&date=2026-11-23

# 换卡单台账（batch 可省略=当前供数批；include_revoked=0 只看生效中）
GET  /api/card-changes?batch=1
# 登记换卡单（JSON）；冲突/非法输入返回 400 与中文 error，事务回滚不写入
POST /api/card-changes   {"batch":1,"old_card":"OLD-A","new_card":"NEW-A","start_date":"2026-11-23","end_date":"2026-11-24"}
# 撤销换卡单（软撤销）
POST /api/card-changes/4/revoke
# 某日换卡校正：返回各站 + 全日的人次/原去重/校正后去重、当天生效单据与合并组；
# 缺少当日分站卡次留存时 HTTP 200 且 available=false、kind=no_detail
GET  /api/correction?batch=1&date=2026-11-23
```

网页表单路由（查询页内使用，带 flash 与 302 回跳）：

- `POST /changes/register`：表单字段 `batch, old_card, new_card, start_date, end_date`（另带 `date/correct` 上下文用于错误回跳）。
- `POST /changes/<id>/revoke`：撤销指定单据。
- `POST /changes/load-demo`：把 `demo/换卡样例.csv` 的 4 张样例单原子登记到指定批次。
- 查询页 GET 参数增加 `correct=1`：渲染换卡校正面板（仍需 `date`）。

## 目录结构

```
app/
  config.py        路径/默认参数/密钥（含换卡样例路径）
  csv_source.py    CSV 编码识别、表头别名、日期归一、校验
  summarize.py     8 种候选构建、256 子集优化、路由规划
  storage.py       SQLite schema（batches/agg_groups/card_counts/card_changes/meta）、批次状态机、原子提交、只读查询
  card_changes.py  换卡单核对（前卡/后卡/成环）、登记/撤销、并查集按日链校正、样例单据解析
  web.py           Flask 路由（页面 + 换卡单表单/API + 查询 API）
  templates/      base/index/trial/query/batches/_macros（query 含换卡校正面板与单据管理）
  static/style.css
demo/
  刷卡样例.csv          内置演示数据（569 行，含跨站同卡）
  generate_demo.py      确定性生成脚本
  换卡刷卡样例.csv      换卡专项流水（16 行，OLD-A/NEW-A、交叠链、撤单演练）
  换卡样例.csv          配套 4 张换卡单（旧卡,新卡,生效起,生效止）
  generate_change_sample.py  换卡样例确定性生成脚本
tests/            24 个 pytest 用例（核心口径 + Web 全流程 + 故障切换 + 换卡规则/交叠/撤单/隔离）
scripts/          Docker 入口与本地启动脚本
Dockerfile / docker-compose.yml / requirements.txt / .dockerignore
交付报告.md        功能清单、实测结果与未完成项
```

## 配置项（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `GSB_DATA_DIR` | 仓库 `./data` | SQLite、上传 CSV、密钥目录（容器内 `/app/data`） |
| `GSB_SECRET_KEY` | 数据目录持久化随机密钥 | Flask 会话签名；多 worker/重启共用 |
| `GSB_MAX_UPLOAD_MB` | `100` | 上传大小上限 |
| `GSB_PORT` | `8000` | 本地 `run_local.sh` 监听端口 |
