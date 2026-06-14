"""Normalized field names and policy constants.

This centralises a small shared vocabulary so exchange wrappers,
simulators, dashboards, and reports should speak the same small vocabulary.
"""

TIMESTAMP = "timestamp"
SYMBOL = "symbol"
SIDE = "side"
PRICE = "price"
QUANTITY = "quantity"
NOTIONAL = "notional"
POSITION = "position"
EQUITY = "equity"
REALIZED_PNL = "realized_pnl"
UNREALIZED_PNL = "unrealized_pnl"
MAX_DRAWDOWN = "max_drawdown"
MAX_DRAWDOWN_PCT = "max_drawdown_pct"

ORDER_ID = "order_id"
ORDER_TYPE = "order_type"
ORDER_STATUS = "status"
ORDER_TYPE_LIMIT = "LIMIT"
ORDER_TYPE_MARKET = "MARKET"
ORDER_STATUS_NEW = "NEW"
ORDER_STATUS_FILLED = "FILLED"
ORDER_STATUS_CANCELED = "CANCELED"
ORDER_STATUS_REJECTED = "REJECTED"

TIME_IN_FORCE = "time_in_force"
TIME_IN_FORCE_GTC = "GTC"
TIME_IN_FORCE_POST_ONLY = "GTX"

EXECUTION_POLICY_MAKER_FIRST = "maker_first"
EXECUTION_POLICY_RISK_TAKER = "risk_taker"
