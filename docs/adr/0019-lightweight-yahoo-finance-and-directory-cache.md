# ADR 0019：直接读取 Yahoo Finance 行情并缓存交易所目录

- **状态**：已接受
- **关系**：更新 ADR 0002 的 Yahoo Finance 接入方式和查询目录实现，保留其适配器、
  供应商标识、代理与手工输入降级决策；ADR 0015 的行情轮询隔离不变。

## 背景

本地代码和已安装依赖显示，旧 Yahoo Finance 取价路径的 `fast_info.last_price`
会读取一年日线来取最后一个未复权收盘价，还可能再取分钟线。WaveMonitor 只读取
一个价格和搜索建议，不使用历史序列、Pandas 或 SDK 的其他功能。原符号查询按请求
构造目录及客户端，即使查询 Yahoo Finance，也会触发 Hyperliquid SDK 初始化时的
元数据请求；连续输入对同一交易所反复获取相同目录。

## 决策

- 用已有 `requests` 直接读取 Yahoo Finance Chart（`5d`、`1d`、不包含盘前盘后）
  和 Search（仅取标的建议），常规查询只发送一次 HTTP GET，每个请求的连接和读取
  各设置 5 秒超时。继续遵循 `WAVEMONITOR_SOCKS5_PROXY`。移除 `yfinance` 依赖，但保留 API 和
  持久化使用的 `yfinance` 标识。
- 取价优先使用最新日线的未复权 Close；最新日线为空时用 `regularMarketPrice`，
  再回退到窗口内最后一个有值的 Close。有效日线响应完全没有报价时，保留一次
  分钟线（`1d`、`1m`）回退。不使用复权价或 `chartPreviousClose`
  （它是查询窗口之前的参考值，不一定是最近一日收盘）。保持类型化取价错误。
- 每个应用实例持有一个符号目录，按需构造 Binance USD-M、COIN-M 和 Hyperliquid
  的目录客户端。各市场独立合并并发刷新，成功的目录缓存 5 分钟，失败或不完整的
  目录缓存 15 秒后重试。仍可返回 Binance 手工输入建议和 Hyperliquid 部分结果。
  Yahoo Finance 搜索按查询发送，不缓存为交易所全量目录。

## 权衡与替代方案

- 保留 SDK 可继续使用其 cookie/crumb 和错误恢复逻辑，但仍引入本项目不使用的
  功能和依赖。直接调用将请求步数及返回数据量限制在实际需要的范围内，但 Yahoo
  Finance 的端点并非有稳定性承诺的接口：若某个出口被限流、拦截或要求认证，
  本实现不会获取 cookie/crumb 或重试，会按现有错误或手工输入路径降级。近期没有
  日线且 Yahoo 未提供 `regularMarketPrice` 的标的，不再回查一年数据。
- 每次查询实时重取整个交易所目录会减少缓存滞后，但代价是频繁重复请求。进程内
  短期缓存允许新上架、暂停和恢复的合约短时间不同步，无需引入共享缓存或后台任务。

## 依据与验证

- 本地旧版适配器、`yfinance` 的 `FastInfo.last_price` 及 `Search` 实现、
  Hyperliquid SDK 的 `Info` 构造过程；目录原始规则见 ADR 0002。
- 使用离线 HTTP 响应验证价格优先级、搜索、超时与错误类型，使用模拟交易所客户端
  验证应用内复用、供应商隔离、过期和并发刷新。未验证真实 Yahoo 端点及区域可用性。
