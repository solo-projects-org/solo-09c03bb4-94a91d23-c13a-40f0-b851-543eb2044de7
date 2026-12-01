"""刷卡 CSV 解析。

约定列：日期、车站、卡片代号（每行一次刷卡，允许同一三元组重复出现）。
表头兼容常见中英文别名；编码兼容 UTF-8（含 BOM）与 GB18030/GBK（Excel 导出）。
解析只在“上传试算”阶段使用；查询供数阶段不再读取任何 CSV。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path

REQUIRED_FIELDS = ("date", "station", "card")

# 表头别名 -> 标准字段。匹配前会做规范化（去空白/下划线、转小写）。
_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("日期", "刷卡日期", "交易日期", "时间", "日期时间", "date", "day", "datetime", "time"),
    "station": ("车站", "站点", "车站名称", "场站", "站点名称", "station", "stationname", "site", "stationid"),
    "card": ("卡片代号", "卡片号", "卡号", "卡片", "卡代号", "卡编号", "卡片编号",
             "card", "cardid", "cardno", "cardcode", "cardnumber", "card_id"),
}


def _normalize_header(cell: str) -> str:
    return re.sub(r"[\s_\-（）()\[\]【】]", "", str(cell)).lower()


_ALIAS_LOOKUP: dict[str, str] = {}
for _field, _aliases in _HEADER_ALIASES.items():
    for _a in _aliases:
        _ALIAS_LOOKUP[_normalize_header(_a)] = _field


_DATE_PATTERNS = (
    re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})$"),
)


def normalize_date(raw: str) -> str:
    """把常见日期写法归一为 YYYY-MM-DD；无法识别则抛 CsvFormatError。"""
    s = (raw or "").strip()
    if not s:
        raise CsvFormatError("日期为空")
    for pat in _DATE_PATTERNS:
        m = pat.search(s)
        if m:
            y, mo, d = (int(x) for x in m.groups())
            if 1 <= mo <= 12 and 1 <= d <= 31:
                return f"{y:04d}-{mo:02d}-{d:02d}"
    raise CsvFormatError(f"无法识别的日期格式：{raw!r}（支持 2026-11-01、2026/11/1、2026年11月1日 等）")


class CsvFormatError(Exception):
    """CSV 结构或内容不符合要求。错误信息面向数据员展示。"""


@dataclass
class CsvLoadResult:
    rows: list[tuple[str, str, str]]
    encoding: str
    header: list[str]
    total_lines: int
    blank_lines: int


def _decode_text(path: Path) -> tuple[str, str]:
    raw = Path(path).read_bytes()
    last_err: Exception | None = None
    for enc in ("utf-8-sig", "gb18030", "utf-8"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError as exc:  # 尝试下一种编码
            last_err = exc
    raise CsvFormatError(f"文件编码无法识别（请另存为 UTF-8 或 GBK 后重试）：{last_err}")


def load_swipe_csv(path: str | Path) -> CsvLoadResult:
    """解析刷卡 CSV，返回规范化后的 (日期, 车站, 卡片代号) 行列表。"""
    path = Path(path)
    if not path.exists():
        raise CsvFormatError(f"CSV 文件不存在：{path}")

    text, encoding = _decode_text(path)
    reader = csv.reader(io.StringIO(text))

    header_row: list[str] | None = None
    header_lineno = 0
    blank_lines = 0
    for lineno, row in enumerate(reader, start=1):
        if not row or all(not (cell or "").strip() for cell in row):
            blank_lines += 1
            continue
        header_row = [c.strip() for c in row]
        header_lineno = lineno
        break

    if header_row is None:
        raise CsvFormatError("CSV 内容为空，缺少表头（应包含：日期、车站、卡片代号）")

    col_index: dict[str, int] = {}
    for idx, cell in enumerate(header_row):
        field = _ALIAS_LOOKUP.get(_normalize_header(cell))
        if field and field not in col_index:
            col_index[field] = idx

    missing = [f for f in REQUIRED_FIELDS if f not in col_index]
    if missing:
        names = {"date": "日期", "station": "车站", "card": "卡片代号"}
        found = "、".join(header_row) if header_row else "(空)"
        raise CsvFormatError(
            f"表头缺少必需列：{'、'.join(names[m] for m in missing)}；"
            f"实际表头为：{found}。请确保每行包含日期、车站、卡片代号三列。"
        )

    rows: list[tuple[str, str, str]] = []
    total_data_lines = 0
    for lineno, row in enumerate(reader, start=header_lineno + 1):
        if not row or all(not (cell or "").strip() for cell in row):
            blank_lines += 1
            continue
        total_data_lines += 1
        max_idx = max(col_index.values())
        if len(row) <= max_idx:
            raise CsvFormatError(f"第 {lineno} 行列数不足，期望至少 {max_idx + 1} 列，实际 {len(row)} 列")

        try:
            date_raw = row[col_index["date"]]
            station = row[col_index["station"]].strip()
            card = row[col_index["card"]].strip()
        except IndexError as exc:  # 理论上前面已拦
            raise CsvFormatError(f"第 {lineno} 行读取失败：{exc}") from exc

        if not date_raw.strip():
            raise CsvFormatError(f"第 {lineno} 行“日期”为空")
        if not station:
            raise CsvFormatError(f"第 {lineno} 行“车站”为空")
        if not card:
            raise CsvFormatError(f"第 {lineno} 行“卡片代号”为空")

        try:
            date = normalize_date(date_raw)
        except CsvFormatError as exc:
            raise CsvFormatError(f"第 {lineno} 行：{exc}") from exc

        rows.append((date, station, card))

    if not rows:
        raise CsvFormatError("CSV 没有任何刷卡数据行（表头之后为空）")

    return CsvLoadResult(
        rows=rows,
        encoding=encoding,
        header=header_row,
        total_lines=total_data_lines + header_lineno,
        blank_lines=blank_lines,
    )
