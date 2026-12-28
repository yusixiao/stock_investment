"""一次性物化历史 qfq 周线:data/market/{market}/weekly/*.parquet。

用法(在项目根目录):
    python scripts/build_weekly_parquet.py            # A 股全量
    python scripts/build_weekly_parquet.py --market A # 同上,显式市场
    python scripts/build_weekly_parquet.py --market HK

后台执行(建议):nohup python scripts/build_weekly_parquet.py > logs/build_weekly.log 2>&1 &
"""
import argparse
import logging
import os
import sys

R = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(R, "backend"))
sys.path.insert(0, R)
os.chdir(R)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

from services.market_data.updaters.weekly_builder import build_weekly  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="A", choices=["A", "HK", "US"])
    args = ap.parse_args()
    result = build_weekly(args.market)
    print(f"done: {result}")


if __name__ == "__main__":
    main()
