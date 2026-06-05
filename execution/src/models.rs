use pyo3::prelude::*;
use serde::Deserialize;

// ---------------------------------------------------------------------------
// Python-facing structs
// ---------------------------------------------------------------------------

/// Result returned by market_order, limit_order, query_order, cancel_order.
/// Always check `success` before reading other fields.
/// Price and quantity fields are kept as String to match Binance JSON exactly
/// and avoid lossy f64 conversion (e.g. "0.01000", "0.00000").
#[pyclass]
#[derive(Clone)]
pub struct OrderResult {
    #[pyo3(get)] pub success:      bool,
    #[pyo3(get)] pub order_id:     u64,
    #[pyo3(get)] pub symbol:       String,
    #[pyo3(get)] pub side:         String,
    #[pyo3(get)] pub status:       String,       // "NEW", "FILLED", "CANCELED", ...
    #[pyo3(get)] pub orig_qty:     String,
    #[pyo3(get)] pub executed_qty: String,
    #[pyo3(get)] pub avg_price:    String,       // "0" until filled
    #[pyo3(get)] pub error_msg:    String,       // non-empty on failure
}

#[pymethods]
impl OrderResult {
    fn __repr__(&self) -> String {
        if self.success {
            format!(
                "OrderResult(id={}, symbol={}, side={}, status={}, qty={}, exec_qty={}, avg_price={})",
                self.order_id, self.symbol, self.side, self.status,
                self.orig_qty, self.executed_qty, self.avg_price
            )
        } else {
            format!("OrderResult(success=False, error='{}')", self.error_msg)
        }
    }
}

impl OrderResult {
    /// Convenience constructor for error results — avoids repeating empty fields.
    pub fn err(msg: String) -> Self {
        OrderResult {
            success:      false,
            order_id:     0,
            symbol:       String::new(),
            side:         String::new(),
            status:       String::new(),
            orig_qty:     String::new(),
            executed_qty: String::new(),
            avg_price:    String::new(),
            error_msg:    msg,
        }
    }
}

/// Result returned by get_balance.
#[pyclass]
#[derive(Clone)]
pub struct BalanceResult {
    #[pyo3(get)] pub success:           bool,
    #[pyo3(get)] pub asset:             String,
    #[pyo3(get)] pub balance:           f64,
    #[pyo3(get)] pub available_balance: f64,
    #[pyo3(get)] pub error_msg:         String,
}

#[pymethods]
impl BalanceResult {
    fn __repr__(&self) -> String {
        if self.success {
            format!(
                "BalanceResult(asset={}, balance={:.4}, available={:.4})",
                self.asset, self.balance, self.available_balance
            )
        } else {
            format!("BalanceResult(success=False, error='{}')", self.error_msg)
        }
    }
}

impl BalanceResult {
    pub fn err(msg: String) -> Self {
        BalanceResult {
            success:           false,
            asset:             String::new(),
            balance:           0.0,
            available_balance: 0.0,
            error_msg:         msg,
        }
    }
}

// ---------------------------------------------------------------------------
// Internal serde structs — used to deserialise Binance JSON, not exposed to Python
// ---------------------------------------------------------------------------

/// Binance order response from POST/GET/DELETE /fapi/v1/order
#[derive(Deserialize, Debug)]
pub struct OrderResponse {
    #[serde(rename = "orderId")]
    pub order_id: Option<u64>,

    pub symbol: Option<String>,
    pub side:   Option<String>,
    pub status: Option<String>,

    #[serde(rename = "origQty")]
    pub orig_qty: Option<String>,

    #[serde(rename = "executedQty")]
    pub executed_qty: Option<String>,

    #[serde(rename = "avgPrice")]
    pub avg_price: Option<String>,

    // Binance error fields
    pub msg:  Option<String>,
    pub code: Option<i64>,
}

/// One entry in the GET /fapi/v2/balance response list
#[derive(Deserialize, Debug)]
pub struct BalanceEntry {
    pub asset:   String,
    pub balance: String,

    #[serde(rename = "availableBalance")]
    pub available_balance: String,
}

/// GET /fapi/v1/positionSide/dual response
#[derive(Deserialize, Debug)]
pub struct PositionModeResponse {
    #[serde(rename = "dualSidePosition")]
    pub dual_side_position: bool,
}

/// Generic Binance error response (code + msg)
#[derive(Deserialize, Debug)]
pub struct BinanceError {
    pub code: Option<i64>,
    pub msg:  Option<String>,
}
