"""闸机流水汇总供数系统（Flask）。

模块划分：
- config:      路径与运行参数
- csv_source:  刷卡 CSV 解析与校验（日期/车站/卡片代号）
- summarize:   各粒度汇总与卡次明细候选、行预算下的频次覆盖优化
- storage:     SQLite 留存、批次状态机、原子切换、只读查询
- web:         Flask 路由与页面
"""

__version__ = "1.0.0"
