import os
import sqlite3
import sys
from pathlib import Path

# 确保项目根目录在 sys.path 中，使 `from backend.xxx` 导入生效
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)
# 确保 backend/ 目录也在 sys.path 中，避免 from config 冲突 site-packages
_backend_dir = str(Path(__file__).resolve().parent)
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

import logging
import logging.handlers
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import LOG_DIR, PORTFOLIO_DB

# 日志配置：同时输出到 stdout 和文件（按天轮转，保留90天）
_log_file = LOG_DIR / "app.log"
_file_handler = logging.handlers.TimedRotatingFileHandler(
    _log_file, when="midnight", backupCount=90, encoding="utf-8"
)
_file_handler.setLevel(logging.DEBUG)
_file_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
)

_console_handler = logging.StreamHandler()
_console_handler.setLevel(logging.INFO)
_console_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S"
    )
)

logging.basicConfig(level=logging.DEBUG, handlers=[_file_handler, _console_handler])
# 降低第三方库的日志级别
logging.getLogger("uvicorn").setLevel(logging.INFO)
logging.getLogger("watchfiles").setLevel(logging.WARNING)

from routers.backtest import router as backtest_router
from routers.backtest_cache import router as backtest_cache_router
from routers.meta import router as meta_router
from routers.market_update import router as market_update_router
from routers.hk_connect import router as hk_connect_router
from routers.monitoring import router as monitoring_router
from scheduler import start_scheduler, shutdown_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    from services.db_schema import init_runtime_tables
    from services.market_data.duckdb_store import init_duckdb_with_health_check, shutdown_duckdb
    from services.market_data.stock_index import init_stock_index

    conn = sqlite3.connect(str(PORTFOLIO_DB))
    try:
        init_runtime_tables(conn)
    finally:
        conn.close()

    from services.market_data.refresh_state import RefreshStateStore

    RefreshStateStore().recover_interrupted()
    init_duckdb_with_health_check()
    init_stock_index()

    # 启动后异步预加载 A 股 MarketBundle(回测/雷达依赖,不阻塞 lifespan)
    # stream 模式(内存受限部署)跳过预载:价格序列按回测请求流式装配,
    # 常驻层只有财务/分红/指数(~0.5G)。resident 模式保持预载。
    from config import DEPLOY

    if DEPLOY.mode != "stream":
        try:
            from services.backtest import data_cache

            data_cache.load_market_async("A")
            logging.getLogger(__name__).info("A 股 MarketBundle 预加载已在后台启动")
        except Exception as e:
            logging.getLogger(__name__).warning(f"MarketBundle 预加载启动失败(忽略): {e}")
    else:
        logging.getLogger(__name__).info("stream 模式:跳过 MarketBundle 预加载(按需流式装配)")

    start_scheduler()

    # MCP(AGENTS.md「产品定位」):确定性核心的 Agent 工具面。
    # 官方模式(docs/run/asgi.md):mount("/", mcp_app) 注册在 REST 路由之后、
    # SPA catch-all 之前(Mount 子路由仅 /mcp,不匹配时 fall through 到
    # catch-all;lifespan 进入 mcp.session_manager.run() —— mount 子 app 的
    # 自带 lifespan 不会运行)。
    from mcp.server.transport_security import TransportSecuritySettings
    from backend.mcp_server import mcp as mcp_server

    # DNS rebinding 保护:mcp 2.x 默认仅 localhost,外网域名访问返回 421。
    # 域名来自部署拓扑(Caddy 网关转发),经 env 配置;Bearer 认证是真正的
    # 访问控制,rebinding 白名单只是协议层一致性。
    _mcp_hosts = os.getenv(
        "STOCKINV_MCP_ALLOWED_HOSTS",
        "127.0.0.1:*,localhost:*,[::1]:*,"
        # 2.x 校验是精确匹配或 base:*(前缀);裸域与带端口形态都要给
        # (Host 头在默认 443 时省略端口,在非常规端口时带端口)
        "43.134.123.53.sslip.io,43.134.123.53.sslip.io:*",
    ).split(",")
    app.mount(
        "/",
        mcp_server.streamable_http_app(
            transport_security=TransportSecuritySettings(
                allowed_hosts=[h.strip() for h in _mcp_hosts if h.strip()],
                allowed_origins=["https://43.134.123.53.sslip.io:*",
                                 "http://127.0.0.1:*", "http://localhost:*"],
            )
        ),
    )
    async with mcp_server.session_manager.run():
        yield
    shutdown_scheduler()
    shutdown_duckdb()


app = FastAPI(title="Stock Investment Platform", lifespan=lifespan)


class MCPBearerAuthMiddleware:
    """/mcp Bearer token 校验(纯 ASGI,外网 Caddy 网关透传 Authorization 头)。

    token 复用网关既有 TG_PROXY_TOKEN 的值,本服务经 env STOCKINV_MCP_TOKEN
    注入同一值(compose 引用宿主 .env,不落仓库)。未设置 env 时 /mcp 仅限
    本机回环访问(开发态;生产部署必须配置)。其余路径不受影响。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
            token = os.getenv("STOCKINV_MCP_TOKEN")
            client_host = (scope.get("client") or ("",))[0]
            allowed = bool(token) or client_host in ("127.0.0.1", "::1")
            if allowed:
                if token:
                    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
                    if headers.get("authorization") != f"Bearer {token}":
                        resp = JSONResponse({"detail": "unauthorized"}, status_code=401)
                        await resp(scope, receive, send)
                        return
                await self.app(scope, receive, send)
                return
            resp = JSONResponse(
                {"detail": "/mcp requires STOCKINV_MCP_TOKEN (no token configured; "
                 "local-only)"},
                status_code=401,
            )
            await resp(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(MCPBearerAuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(backtest_router)
app.include_router(backtest_cache_router)
app.include_router(meta_router)
app.include_router(market_update_router)
app.include_router(hk_connect_router)
app.include_router(monitoring_router)


@app.get("/api/health")
def health_check():
    # 浮现写入完整性护栏状态: 近 24h 内有违规(拒写或 force 放行)→ degraded,
    # 提示排查(数据更新任务疑似试图销毁源数据)。历史违规不会永久拉红。
    from backend.repositories.base import read_integrity_violations

    integrity = read_integrity_violations(limit=10)
    status = "degraded" if integrity["recent_24h"] > 0 else "ok"
    return {"status": status, "data_integrity": integrity}


# ---------- 前端静态托管(生产部署;dist 不存在时本段为 no-op)----------
# API 路由已在上方注册,优先匹配;mount + SPA catch-all 兜住 /backtest 等
# 前端路由的刷新请求(返回 index.html,由 react-router 接管)。
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import BASE_DIR

_FRONTEND_DIST = BASE_DIR / "frontend" / "dist"
if _FRONTEND_DIST.exists():
    app.mount(
        "/assets",
        StaticFiles(directory=_FRONTEND_DIST / "assets"),
        name="frontend-assets",
    )

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        candidate = _FRONTEND_DIST / full_path
        if (
            full_path
            and candidate.is_file()
            and candidate.resolve().is_relative_to(_FRONTEND_DIST.resolve())
        ):
            return FileResponse(candidate)
        return FileResponse(_FRONTEND_DIST / "index.html")
