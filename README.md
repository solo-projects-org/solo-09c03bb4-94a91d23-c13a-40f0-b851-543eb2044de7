# 闸机流水归档后的有限行数汇总供数系统

闸机刷卡流水归档后，数据员需要用**有限行数的汇总**为常用客流查询供数。
本项目用 Flask + SQLite 实现：上传含 **日期、车站、卡片代号** 的刷卡 CSV（每行一次刷卡），
填写**汇总行数上限**与**按日 / 按站 / 按日分站 / 查全量**四种查法的频次，
系统在 8 种汇总产物中枚举选出“总行数不超限、覆盖频次最高”的组合（每种查法只计一次）；
确认提交后汇总写入 SQLite 并原子切换供数范围。网页查询只读取 SQLite 留存的汇总，
给出准确的人次与去重人数，并明确标注哪些查法无法供数。换批试算期间旧批照常可查，
提交失败继续供旧批。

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

运行自动化测试（含跨站去重、换批失败回滚、演示样例对账）：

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
```

## 目录结构

```
app/
  config.py       路径/默认参数/密钥
  csv_source.py   CSV 编码识别、表头别名、日期归一、校验
  summarize.py    8 种候选构建、256 子集优化、路由规划
  storage.py      SQLite schema、批次状态机、原子提交、只读查询
  web.py          Flask 路由（页面 + API）
  templates/      base/index/trial/query/batches/_macros
  static/style.css
demo/
  刷卡样例.csv     内置演示数据（569 行，含跨站同卡）
  generate_demo.py 确定性生成脚本
tests/            12 个 pytest 用例（核心口径 + Web 全流程 + 故障切换）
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
