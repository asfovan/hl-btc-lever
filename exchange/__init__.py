# hl-alpha 交易所层:Hyperliquid 适配。
# hl_info     — 公开行情(手写 REST,对齐 binance_client 的加固模式 + K线完整性五道防线)
# hl_exchange — 下单/撤单/杠杆(走官方 hyperliquid-python-sdk 的 EIP-712 签名)
# hl_account  — 账户/持仓/成交查询
# exchange_rules — szDecimals 数量/价格取整 + OrderPlan 归一化
# credentials — agent wallet 凭据
