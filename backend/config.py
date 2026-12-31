from pathlib import Path

import os
from dataclasses import dataclass

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
# 业务数据唯一来源:data/market/{A,HK,US}/{daily,adjust_factor,dividend,financial/...}
# 旧路径 (data/{kline,valuation,dividend,financial,indicators}/A/) 已废弃,见 AGENTS.md 铁律
META_DIR = DATA_DIR / "meta"
MARKET_DIR = DATA_DIR / "market"
# 策略已迁入回测子系统:backend/services/backtest/strategies/(2026-06-14)
STRATEGY_DIR = Path(__file__).resolve().parent / "services" / "backtest" / "strategies"
# UI/回测只加载已发布策略:.../strategies/deployed/。在研策略放 .../strategies/experiments/,不进 UI
DEPLOYED_STRATEGY_DIR = STRATEGY_DIR / "deployed"
LOG_DIR = BASE_DIR / "logs"
PORTFOLIO_DB = DATA_DIR / "portfolio.db"

LOG_DIR.mkdir(parents=True, exist_ok=True)
META_DIR.mkdir(parents=True, exist_ok=True)
MARKET_DIR.mkdir(parents=True, exist_ok=True)

LOG_RETENTION_DAYS = 90

SCHEDULER_HOUR = 15
SCHEDULER_MINUTE = 30

@dataclass(frozen=True)
class DeployConfig:
    """DSA_* 部署开关的单一解析点(CONTEXT.md「DeployConfig」,R3-S1 落地)。

    此前 9+ 个 DSA_ 变量散在 8 个模块各自 os.getenv(21 处解析),同一
    DSA_BUNDLE_START_DATE 被 3 处解析成 2 种语义 —— 拆成具名字段:
    bundle_trim_date(SQL 层历史截断)与 lightweight_views(跳过财务
    大视图)同源但语义显式分离。模块级 DEPLOY 在进程启动时解析一次;
    需要覆盖部署开关的脚本(如 scripts/verify_streaming.py)必须在
    import backend 之前设置 env(既有约定:import-time 冻结)。"""

    mode: str                        # DSA_BUNDLE_MODE: resident | stream
    bundle_granularity: str          # DSA_BUNDLE_GRANULARITY: daily | weekly
    stream_granularity: str          # DSA_STREAM_GRANULARITY: weekly | daily
    bundle_trim_date: str | None     # DSA_BUNDLE_START_DATE(历史截断日期)
    lightweight_views: bool          # 同上变量,bool 语义 = 跳过财务大视图
    float32: bool                    # DSA_BUNDLE_FLOAT32
    skip_hkus: bool                  # DSA_BUNDLE_SKIP_HKUS
    markets: str                     # DSA_BUNDLE_MARKETS
    duckdb_memory_limit: str | None  # DSA_DUCKDB_MEMORY_LIMIT
    stream_window_weeks: int         # DSA_STREAM_WINDOW_WEEKS
    stream_warmup_weeks: int         # DSA_STREAM_WARMUP_WEEKS
    stream_window_days: int          # DSA_STREAM_WINDOW_DAYS
    stream_batch_size: int           # DSA_STREAM_BATCH_SIZE

    @classmethod
    def from_env(cls) -> "DeployConfig":
        trim = os.getenv("DSA_BUNDLE_START_DATE") or None
        bundle_granularity = os.getenv("DSA_BUNDLE_GRANULARITY", "daily").lower()
        return cls(
            mode=os.getenv("DSA_BUNDLE_MODE", "resident"),
            bundle_granularity=bundle_granularity,
            stream_granularity=os.getenv(
                "DSA_STREAM_GRANULARITY", bundle_granularity
            ).lower(),
            bundle_trim_date=trim,
            lightweight_views=bool(trim),
            float32=os.getenv("DSA_BUNDLE_FLOAT32", "0") == "1",
            skip_hkus=os.getenv("DSA_BUNDLE_SKIP_HKUS", "0") == "1",
            markets=os.getenv("DSA_BUNDLE_MARKETS", "A").upper(),
            duckdb_memory_limit=os.getenv("DSA_DUCKDB_MEMORY_LIMIT") or None,
            stream_window_weeks=int(os.getenv("DSA_STREAM_WINDOW_WEEKS", "52")),
            stream_warmup_weeks=max(int(os.getenv("DSA_STREAM_WARMUP_WEEKS", "60")), 1),
            stream_window_days=int(os.getenv("DSA_STREAM_WINDOW_DAYS", "250")),
            stream_batch_size=int(os.getenv("DSA_STREAM_BATCH_SIZE", "500")),
        )


DEPLOY = DeployConfig.from_env()

# 回测数据粒度(feat/weekly-engine):weekly 模式下 bundle 以物化周线
# (data/market/{market}/weekly/)为底座,引擎时间轴为每周最后交易日,
# Broker 成交价取周五收盘、涨跌停检查关闭;daily 模式保持现状(默认)。
# R3-S1:BUNDLE_GRANULARITY 改为 DeployConfig 别名(单一解析点)。
BUNDLE_GRANULARITY = DEPLOY.bundle_granularity
