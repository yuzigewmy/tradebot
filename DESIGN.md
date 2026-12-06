# Meridian Quant Atelier · 视觉设计规范

面向长时间盯盘与多周期交叉核验的量化研究与自动执行工作台。界面摒弃泛化的暖米白卡片堆叠与装饰性渐变，采用**冷调钨钢灰阶（Hue 255）**构建精密仪器面板，支持**暗夜黑曜石（Obsidian Dark，默认）**与**极昼冷白（Alabaster Light）**双模切换；以**琥珀金（Signal Amber）**标识主控操作，以**翡翠青（Jade）**与**朱砂红（Vermilion）**严格区分多空与盈亏方向。

## Palette (OKLCH)

### Dark Theme (Default · Obsidian Desk)
- `--canvas`: `oklch(0.138 0.009 255)` — 主背景画布
- `--well`: `oklch(0.116 0.008 255)` — 下沉式图表/数据槽与输入底色
- `--panel`: `oklch(0.172 0.011 255)` — 仪器面板主表面
- `--panel-elevated`: `oklch(0.202 0.012 255)` — 悬浮与激活控件层
- `--ink`: `oklch(0.955 0.005 255)` — 主文字与核心读数（对比度 > 14:1）
- `--ink-soft`: `oklch(0.815 0.008 255)` — 次级正文（对比度 > 8:1）
- `--muted`: `oklch(0.665 0.011 255)` — 辅助标签与刻度（对比度 ≥ 4.8:1）
- `--line`: `oklch(0.255 0.012 255)` — 1px 结构分隔线
- `--line-strong`: `oklch(0.335 0.015 255)` — 控件描边
- `--primary`: `oklch(0.76 0.148 68)` — 琥珀信号金（主操作色，配深色字 `oklch(0.16 0.02 62)`）
- `--positive`: `oklch(0.72 0.145 162)` — 多头 / 盈利 / 在线
- `--negative`: `oklch(0.68 0.185 24)` — 空头 / 止损 / 告警

### Light Theme (Alabaster Daylight)
- `--canvas`: `oklch(0.974 0.004 255)` — 冷白画布（零米黄偏色）
- `--well`: `oklch(0.948 0.006 255)` — 下沉槽位
- `--panel`: `oklch(1 0 0)` — 纯白面板
- `--ink`: `oklch(0.185 0.014 255)` — 深钨钢正文
- `--muted`: `oklch(0.455 0.012 255)` — 辅助标签（对比度 ≥ 5.1:1）
- `--primary`: `oklch(0.47 0.132 58)` — 深琥珀主操作色（配纯白字，对比度 ≥ 5.0:1）
- `--positive`: `oklch(0.43 0.12 162)` — 多头 / 盈利
- `--negative`: `oklch(0.48 0.175 24)` — 空头 / 亏损

## Typography & Spatial Grid

- 正文与控件采用系统无衬线字体栈（Inter / SF Pro / PingFang SC / Microsoft YaHei UI），固定字阶（11.5px / 12.5px / 13.5px / 15px / 20px / 28px）。
- 所有价格、指标、仓位、时间戳、哈希值统一采用等宽字体栈（JetBrains Mono / SFMono / Cascadia Mono）并强制开启 `tabular-nums`。
- 主工作区最大宽度 `1440px`，面板内部以 `1px` 结构线（Hairline Ledger）划分功能区，圆角克制（4px / 6px / 10px），禁止浮夸大圆角与模糊弥散阴影。

## Components & States

- 顶栏集成几何品牌徽标、运行环境遥测胶囊、模块导航、实时 UTC 时钟与日夜主题切换器。
- 原生表单控件定制 SVG 下拉箭头与清晰 `:focus-visible` 焦点环；加载态保留语义文案与骨架屏；涨跌与状态始终“文字 + 色彩 + 指示点”三重编码，并完整支持 `prefers-reduced-motion: reduce`。
