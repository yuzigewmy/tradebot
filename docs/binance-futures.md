# 币安 USDⓈ-M 永续自动下单

在运行 Tradebot 的本机或服务器上编辑 `.env`，保存后重启服务。`BINANCE_FUTURES_MODE` 决定永续监控使用的数据和订单环境。

| 值 | 启动后的行为 |
| --- | --- |
| `off` | 使用原来的 OKX 研究和模拟监控，也是默认值 |
| `quotes` | 启动 BTC、ETH、SOL、DOGE 的币安公开行情监控，页面和微信查询使用币安正式环境的报价，不需要密钥 |
| `demo` | 使用币安 Demo 的行情和账户，四个合约均自动启动各自的专属策略 |
| `live` | BTC、ETH、SOL 自动执行，DOGE 每次启动时仅观察行情 |

`demo` 与 `live` 使用各自的 HMAC API 密钥。由账户持有人将密钥填入运行实例的私有 `.env` 或由服务管理器注入同名环境变量。

Windows 本机可在私有 `.env.binance-live` 里配置 `live` 和实盘密钥，再运行 `powershell -File .\start.ps1 -Live -Background`。控制页监听 `127.0.0.1:8765`，启动日志写入 `logs/`。停止旧实例后再启动，确保同一个微信绑定只有一个进程使用。

```dotenv
BINANCE_FUTURES_MODE=demo
BINANCE_FUTURES_API_KEY=
BINANCE_FUTURES_API_SECRET=
```

为合约专用账户启用**读取**和 **USDⓈ-M 永续交易**权限，关闭提现权限。正式环境应允许服务机请求实际使用的公网出口 IP。如果请求通过代理发出，白名单填写代理实际出口 IP。账户需使用**单向持仓**、**单资产模式**并关闭自动追加保证金。自动交易的合约不应有其他策略或手动仓位、挂单。专属策略根据 USDT 钱包余额、计划止损距离和费用估算单笔风险，名义仓位另受各策略的上限约束。下单数量按币安的数量步长向下取整。可用 USDT 不足、数量或名义额低于下单门槛时，跳过该笔入场。

DOGEUSDT 只使用独立策略 `doge_don10_rsi`。实盘如需开启，在永续监控页选择 DOGE / USDT，将运行模式切换为「自动下单并推送」并应用。服务重启后恢复为行情观察，已有仓位的保护和退出继续运行。

DOGE 仅评估已收盘的 K 线。以下条件按顺序判断，同一时点最多发一条信号。

| 触发条件 | 初始止损距离 | 目标 | 跟踪距离 | 最长持仓 |
| --- | --- | --- | --- | --- |
| 日线 ADX(14) ≤ 25，收盘首次突破前 10 日最高价做多或跌破最低价做空 | 1.5 倍日线 ATR | 10R | 3 倍日线 ATR | 21 天 |
| 日线 ATR(14)/收盘价低于前 60 日中位数，日线 RSI(14) 上穿 45 做多或下穿 55 做空 | 1 倍日线 ATR | 12R | 2.8 倍日线 ATR | 35 天 |
| 日线收盘高于 EMA50 时 4H RSI(21) 上穿 35 做多，低于 EMA50 时下穿 65 做空 | 2 倍 4H ATR | 10R | 3 倍 4H ATR | 10 天 |

DOGE 使用 5 倍逐仓，计划单笔风险上限 4.5%，名义仓位最多为钱包余额的 0.5 倍。初始止损距离限制在入场价的 0.5% 至 8.5%，做空目标距离最多为入场价的 70%。达到 1.5R 后启用保本规则。日线和 4H 信号冷却时间分别为 24 小时和 12 小时。实际损益受滑点、费用和成交情况影响。

开仓信号发布后，执行器核对资金和退出价位，随即在入场窗内提交市价单。开仓参考价用于计算交易计划，实际入场价以币安撮合回报为准。每个合约最多管理一仓，使用 USDⓈ-M 官方 SDK 设置逐仓和杠杆。币安确认入场成交后，执行器先挂止损再挂止盈，保护单只关闭该合约已有仓位。止盈止损按币安最新合约成交价触发，实际平仓价以撮合回报为准。达到持仓截止时间或确认保护单无法挂设时，执行器提交只减仓平仓单。子 agent 的提前止盈止损判断通过微信提醒，到期和保护失败退出按固定规则执行。资金费以币安实际结算为准，策略按发布信号时的结算时间预留退出窗口。

页面和微信会显示交易环境以及入场、保护挂单和结案状态。结案盈亏依据币安成交、已入账的手续费和资金费。非 USDT 手续费单列。页面的「停止开新仓」只停止该币种产生新信号，已开仓位继续追踪。页面的「行情观察」也可暂停新入场。SQLite 账本随 `data/` 一起保存。使用相同币安账户的执行服务应只运行一份。迁移时保留对应模式的账本和微信状态。如果切到其它运行模式，先在原模式确认已无在管持仓或挂单。

验收时先用 `quotes` 检查 `/api/perpetual/BTC-USDT-SWAP`、`/api/perpetual/ETH-USDT-SWAP`、`/api/perpetual/SOL-USDT-SWAP`、`/api/perpetual/DOGE-USDT-SWAP` 的 `exchange`、`charts` 和 `quote`。再配置 Demo 密钥，用真实 Demo 回报验证账户签名、开仓、保护、平仓和微信。微信若尚未绑定，可扫码并给机器人发一条私聊。`/api/health` 显示当前执行环境和交易状态。币安 `order/test` 接口可检查参数，验证成交和保护单要使用 Demo 撮合。

参考：[币安官方 Python SDK](https://github.com/binance/binance-connector-python)、[USDⓈ-M REST 说明](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info)、[开仓与平仓](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Order)、[止盈止损条件单](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order)。
