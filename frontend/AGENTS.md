# AGENTS.md — 前端(React)

> 本文件聚焦**前端**。跨切面铁律(沟通语言、TODO 规范、审视铁律等)见根 `AGENTS.md`。
> 2026-12-31(R5 架构评审 F1)按平台裁剪后现状重写;死代码已清理,勿恢复已删模块。

## 技术栈

- React 19 + TypeScript + Vite 7 + Tailwind v4 + react-router 7 + next-themes(主题)。
- 图标:@remixicon/react;HTTP:axios(`api/index.ts` 统一客户端 + ParsedApiError 拦截器)。
- **端口**:3001(`vite.config.ts`),代理 `/api → 127.0.0.1:8000`。
- npm name 是 `dsa-web`(早期 daily_stock_analysis 遗留)。
- ⚠️ **已裁剪依赖勿复用**:zustand(零 store)/ recharts / lightweight-charts /
  camelcase-keys 已从 package.json 移除(R5-F1);图表类需求另选型再装。
- 从 Vue 迁到 React(2025 末):旧版备份保留在 `frontend/src_vue_backup/`。

## 页面与组件结构(2026-08 平台裁剪后现状)

单页应用:唯一路由 `/backtest`(App.tsx)→ BacktestPage + **4 个 tab**:
策略回测(BacktestAnalysis)/ 回测历史(BacktestHistory)/ 策略雷达(StrategyRadar)/
市场监控(MarketMonitor)。

```
frontend/src/
├── components/
│   ├── backtest/   # 4 tab 主体:Config/Analysis/History/Radar/Monitor + hooks
│   ├── common/     # 仅活组件:Badge/Button/Card/ConfirmDialog/Input/EyeToggleIcon/
│   │               #   Select/Tooltip(barrel 只导出这些 + Shell/Theme)
│   ├── layout/     # Shell / DataCacheStatusBar
│   └── theme/      # ThemeProvider / ThemeToggle(next-themes)
├── api/            # index(axios 客户端)/ backtestEngine / backtestCache /
│                   #   monitoring / error(ParsedApiError)/ history
├── hooks/          # 仅活 hooks(通用 UI hooks 已随裁剪删除)
└── utils/          # cn / marketLabel(SSOT,市场中文标签一律走它)/ format 等
```

- ⚠️ **无全局 store**(zustand 已删);状态在页面/组件内 useState + hooks。
- api 前缀双约定(历史遗留):backtest=`/api/backtest`、monitoring=`/api/v1/monitoring`,
  新端点接线前先查 `backend/routers/*` 的真实 prefix。

## 市场下拉与港股通

市场下拉含"港股通"(`DisplayMarket = 'A'|'HK'|'US'|'HK_CONNECT'`,
`toCacheMarket()` 映射回 HK;`CacheMarket` 保持 3 值,API 契约不动)。

## 历史教训

- **LLMChannelEditor 不兼容后端 SSOT**(2026-05-24):字段命名差太多,已隐藏不调用,
  后续若要做 channel UI 必须**重写**而非沿用。
- **敏感字段不通过 HTTP 下发真实值**(产品级铁律),三态 mask 语义,前端"显示密码"按钮无意义。
- **StrategyGroup 整套已砍**(2026-05-19),前端三层 UI 不要再做。
- **删代码先验 barrel**:R5 清理时 common 组件经 `from '../common'` 相对 barrel 导入,
  按"直接路径 importer"分析会误判死亡 —— 删除前必须全量解析 barrel 具名导入。

## 测试

```bash
cd frontend && npm test            # vitest(当前 18 文件 / 73 用例)
cd frontend && npm run test:smoke  # Playwright smoke
cd frontend && npx tsc --noEmit    # 类型检查
cd frontend && npm run lint        # ESLint
cd frontend && npm run build       # tsc -b && vite build
```
