"""单批查询内存验证(服务器容器内跑;ru_maxrss 是进程峰值)。"""
import sys, os, resource
sys.path.insert(0, "/app/backend")
sys.path.insert(0, "/app")
os.chdir("/app/backend")

from services.market_data.duckdb_store import DuckDBStore

store = DuckDBStore()
print("views RSS MB:", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, flush=True)

SKIP_FULL = os.getenv("SKIP_FULL", "1") == "1"
if not SKIP_FULL:
    d = store.query_valuation_bulk("A", None, start="2014-01-01")
    print("after full fetchdf RSS MB:", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, flush=True)
    print("rows:", sum(len(v) for v in d.values()), flush=True)
    del d

# 分批对照
syms = store.query("SELECT DISTINCT _symbol FROM v_a_daily ORDER BY _symbol")["_symbol"].tolist()
out = {}
for i in range(0, len(syms), 150):
    out.update(store.query_valuation_bulk("A", syms[i:i+150], start="2014-01-01"))
print("after batched RSS MB:", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, flush=True)
print("batched rows:", sum(len(v) for v in out.values()), flush=True)
