"""一次性物化财务投影单文件:data/market/{market}/financial_lite/*.parquet。

用法(在项目根目录,建议后台):
    nohup python scripts/build_financial_lite.py > logs/build_finlite.log 2>&1 &
"""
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

from services.market_data.updaters.financial_lite_builder import (  # noqa: E402
    build_financial_lite,
)

if __name__ == "__main__":
    results = build_financial_lite("A")
    for k, v in results.items():
        print(k, v)
