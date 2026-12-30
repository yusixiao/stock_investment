"""财务投影物化(financial_lite)— 把 4 张财务 raw parquet(5858 文件 × ~200
列,schema 不齐)投影为业务列子集,各写**单文件** parquet。

动机(2026-12-28,feat/weekly-engine):
- DuckDBStore 轻量模式不再为 raw 财务建 union_by_name glob 大视图(合并
  schema 需读全部 footer,实测吃 3-4G 内存)。
- strategies/utils(growth / growth_long / balance_long / financial / st_filter)
  直接对 v_a_indicator / v_a_balance 执行 SQL —— 为保持 SQL 零修改,轻量
  模式下这些视图改指向 financial_lite 单文件(schema 统一、无 union 成本)。
- 投影列 = utils 直接 SQL 引用的列 ∪ _PERIODIC_COLS(data_cache 财务加载)
  的并集;raw 缺失列(如 indicator.FCFF_BACK)物化为 NaN,与视图 NULL 占位
  语义一致。
- balance.MONETARYFUNDS 物化自 raw CASH_EQUIVALENTS(与 periodic_report
  视图的同义统一口径一致)。

输出:data/market/{market}/financial_lite/{indicator,income,balance,cashflow}.parquet
"""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from config import MARKET_DIR

logger = logging.getLogger(__name__)

LITE_DIR_NAME = "financial_lite"

# 各类型物化列(_PERIODIC_COLS ∪ utils 直接 SQL 列;raw 缺失列填 NaN)
LITE_COLUMNS: dict[str, list[str]] = {
    "indicator": [
        # data_cache _PERIODIC_COLS
        "EPSJB", "ROEJQ", "ROA", "ROIC", "BPS", "DILUTED_EPS", "XSMLL", "XSJLL",
        "ZCFZL", "LD", "GROSS_PROFIT_YOY", "OPERATE_INCOME_YOY",
        "PARENT_NETPROFIT_YOY", "PARENTNETPROFIT", "TOTAL_SHARE", "FCFF_BACK",
        "PARENTNETPROFITTZ",
        # growth / growth_long / financial 直接 SQL
        "TOTALOPERATEREVETZ", "KCFJCXSYJLRTZ", "NCO_NETPROFIT",
        "TOTALOPERATEREVE",
    ],
    "income": [
        "PARENT_NETPROFIT", "NETPROFIT", "OPERATE_INCOME", "OPERATE_PROFIT",
        "TOTAL_PROFIT", "BASIC_EPS", "OPERATE_EXPENSE", "FINANCE_EXPENSE",
        "INCOME_TAX", "TOTAL_OPERATE_INCOME", "DEDUCT_PARENT_NETPROFIT",
    ],
    "balance": [
        "TOTAL_ASSETS", "TOTAL_LIABILITIES", "TOTAL_EQUITY", "TOTAL_PARENT_EQUITY",
        "FIXED_ASSET", "INTANGIBLE_ASSET", "INVENTORY", "ACCOUNTS_RECE",
        "SHARE_CAPITAL", "GOODWILL", "INDUSTRY_NAME", "DEBT_ASSET_RATIO",
        # 物化自 raw CASH_EQUIVALENTS(别名)
        "MONETARYFUNDS",
    ],
    "cashflow": [
        "NETCASH_OPERATE", "NETCASH_INVEST", "NETCASH_FINANCE", "BEGIN_CCE",
        "END_CCE", "CCE_ADD", "CAPEX", "CONSTRUCT_LONG_ASSET",
    ],
}

# raw 物理列名 → lite 业务列名(其余同名单射)
RAW_ALIASES: dict[str, dict[str, str]] = {
    "balance": {"MONETARYFUNDS": "CASH_EQUIVALENTS"},
}

# raw 文件普遍缺失、物化时补 NaN 的列(与视图 NULL 占位一致)
OPTIONAL_MISSING = {"indicator": {"FCFF_BACK", "TOTAL_SHARE"}}


def lite_dir(market: str) -> Path:
    return MARKET_DIR / market / LITE_DIR_NAME


def build_financial_lite(market: str = "A") -> dict[str, dict]:
    """逐类型物化财务投影单文件。返回 {fin_type: {rows, missing_cols}}。"""
    import time

    results: dict[str, dict] = {}
    for fin_type, cols in LITE_COLUMNS.items():
        t0 = time.time()
        raw_dir = MARKET_DIR / market / "financial" / fin_type
        if not raw_dir.exists():
            logger.warning("financial_lite skip: %s missing", raw_dir)
            continue
        aliases = RAW_ALIASES.get(fin_type, {})
        frames: list[pd.DataFrame] = []
        missing: set[str] = set()
        files = sorted(raw_dir.glob("*.parquet"))
        for f in files:
            try:
                df = pd.read_parquet(f)
            except Exception as e:  # noqa: BLE001
                logger.warning("financial_lite: bad file %s (%s)", f.name, e)
                continue
            series: dict[str, pd.Series] = {
                "_symbol": f.stem,
                "NOTICE_DATE": df["NOTICE_DATE"] if "NOTICE_DATE" in df.columns else None,
                "REPORT_DATE": df["REPORT_DATE"] if "REPORT_DATE" in df.columns else None,
            }
            for col in cols:
                src = aliases.get(col, col)
                if src in df.columns:
                    # object 列(baostock 对部分行业全 NaN)转数值,与视图
                    # union_by_name 推断的 Int32/DOUBLE 对齐(2026-12-29)
                    s = df[src]
                    if str(s.dtype) == "object":
                        s = pd.to_numeric(s, errors="coerce")
                    series[col] = s
                else:
                    missing.add(col)
                    series[col] = pd.Series([None] * len(df), dtype="float64")
            frames.append(pd.DataFrame(series))
        if not frames:
            logger.warning("financial_lite: no readable files in %s", raw_dir)
            continue
        merged = pd.concat(frames, ignore_index=True)
        # 列顺序:键列在前,业务列按 LITE_COLUMNS 顺序
        ordered = ["_symbol", "NOTICE_DATE", "REPORT_DATE"] + [
            c for c in cols if c in merged.columns
        ]
        merged = merged[ordered].sort_values(["_symbol", "REPORT_DATE"]).reset_index(drop=True)
        out_dir = lite_dir(market)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{fin_type}.parquet"
        tmp = out_dir / f"{fin_type}.tmp"
        merged.to_parquet(tmp, index=False)
        tmp.replace(out)
        results[fin_type] = {
            "rows": len(merged),
            "symbols": merged["_symbol"].nunique(),
            "missing_cols": sorted(missing - OPTIONAL_MISSING.get(fin_type, set())),
            "elapsed_sec": round(time.time() - t0, 1),
        }
        logger.info("financial_lite: %s %s", fin_type, results[fin_type])
    return results
