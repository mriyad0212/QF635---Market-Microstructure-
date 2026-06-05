use pyo3::prelude::*;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::models::{BalanceEntry, BalanceResult, BinanceError, OrderResponse, OrderResult, PositionModeResponse};
use crate::signer::sign_params;

const ORDER_PATH:         &str = "/fapi/v1/order";
const BALANCE_PATH:       &str = "/fapi/v2/balance";
const LEVERAGE_PATH:      &str = "/fapi/v1/leverage";
const POSITION_MODE_PATH: &str = "/fapi/v1/positionSide/dual";

// ---------------------------------------------------------------------------
// ExecutionGateway — Python-facing class
// ---------------------------------------------------------------------------

#[pyclass]
pub struct ExecutionGateway {
    api_key:    String,
    api_secret: String,
    base_url:   String,
    symbol:     String,
    session:    reqwest::blocking::Client,
}

#[pymethods]
impl ExecutionGateway {
    /// Create a new gateway.
    ///
    /// testnet=True  → https://testnet.binancefuture.com  (demo account)
    /// testnet=False → https://fapi.binance.com           (real account — use with caution)
    #[new]
    pub fn new(api_key: &str, api_secret: &str, symbol: &str, testnet: bool) -> Self {
        let base_url = if testnet {
            "https://testnet.binancefuture.com".to_string()
        } else {
            "https://fapi.binance.com".to_string()
        };

        ExecutionGateway {
            api_key:    api_key.to_string(),
            api_secret: api_secret.to_string(),
            base_url,
            symbol:     symbol.to_uppercase(),
            session:    reqwest::blocking::Client::new(),
        }
    }

    // -----------------------------------------------------------------------
    // Account setup
    // -----------------------------------------------------------------------

    /// Set leverage for the gateway's symbol.
    /// Call once on startup before placing orders.
    /// Returns an empty string on success, or an error message on failure.
    pub fn set_leverage(&self, leverage: u32) -> String {
        let params: Vec<(&str, String)> = vec![
            ("symbol",    self.symbol.clone()),
            ("leverage",  leverage.to_string()),
            ("timestamp", now_millis()),
        ];

        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{LEVERAGE_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .post(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        match response {
            Err(e) => format!("Network error: {e}"),
            Ok(resp) => {
                let status = resp.status();
                if !status.is_success() {
                    let body = resp.text().unwrap_or_else(|_| status.to_string());
                    return format!("HTTP {status}: {body}");
                }
                String::new()   // empty = success
            }
        }
    }

    /// Get the current position mode for the account.
    /// Returns "ONE_WAY" (dualSidePosition=false) or "HEDGE" (dualSidePosition=true),
    /// or an error message string on failure.
    pub fn get_position_mode(&self) -> String {
        let params: Vec<(&str, String)> = vec![
            ("timestamp", now_millis()),
        ];
        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{POSITION_MODE_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .get(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        match response {
            Err(e) => format!("Network error: {e}"),
            Ok(resp) => {
                let status = resp.status();
                if !status.is_success() {
                    let body = resp.text().unwrap_or_else(|_| status.to_string());
                    return format!("HTTP {status}: {body}");
                }
                match resp.json::<PositionModeResponse>() {
                    Err(e)   => format!("Parse error: {e}"),
                    Ok(data) => if data.dual_side_position { "HEDGE".to_string() } else { "ONE_WAY".to_string() },
                }
            }
        }
    }

    /// Set account to one-way position mode (dualSidePosition=false).
    /// Required for the MA crossover flip logic (single order closes + opens).
    /// Returns empty string on success, or an error message on failure.
    /// Binance error -4059 ("No need to change") is treated as success.
    pub fn set_one_way_mode(&self) -> String {
        let params: Vec<(&str, String)> = vec![
            ("dualSidePosition", "false".to_string()),
            ("timestamp",        now_millis()),
        ];
        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{POSITION_MODE_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .post(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        match response {
            Err(e) => format!("Network error: {e}"),
            Ok(resp) => {
                let status = resp.status();
                if status.is_success() {
                    return String::new();   // already done
                }
                // Parse the body to check for -4059 (already in one-way mode)
                match resp.json::<BinanceError>() {
                    Ok(err) if err.code == Some(-4059) => String::new(), // already one-way
                    Ok(err) => format!(
                        "Exchange error {}: {}",
                        err.code.unwrap_or(0),
                        err.msg.unwrap_or_default()
                    ),
                    Err(_) => format!("HTTP {status}"),
                }
            }
        }
    }

    // -----------------------------------------------------------------------
    // Order placement
    // -----------------------------------------------------------------------

    /// Place a MARKET order. Fills immediately at best available price.
    /// side: "BUY" or "SELL"
    pub fn market_order(&self, side: &str, quantity: f64) -> OrderResult {
        let params: Vec<(&str, String)> = vec![
            ("symbol",      self.symbol.clone()),
            ("side",        side.to_uppercase()),
            ("type",        "MARKET".to_string()),
            ("quantity",    format_qty(quantity)),
            ("recvWindow",  "10000".to_string()),
            ("timestamp",   now_millis()),
        ];

        self.post_order(params)
    }

    /// Place a LIMIT order. Sits in the order book until filled or cancelled.
    /// side:           "BUY" or "SELL"
    /// time_in_force:  "GTC" (Good Till Cancelled) or "GTX" (Post-Only)
    pub fn limit_order(&self, side: &str, quantity: f64, price: f64, time_in_force: &str) -> OrderResult {
        let params: Vec<(&str, String)> = vec![
            ("symbol",       self.symbol.clone()),
            ("side",         side.to_uppercase()),
            ("type",         "LIMIT".to_string()),
            ("quantity",     format_qty(quantity)),
            ("price",        format_price(price)),
            ("timeInForce",  time_in_force.to_uppercase()),
            ("recvWindow",   "10000".to_string()),
            ("timestamp",    now_millis()),
        ];

        self.post_order(params)
    }

    // -----------------------------------------------------------------------
    // Order management
    // -----------------------------------------------------------------------

    /// Query the current status of an order by its exchange-assigned ID.
    /// Useful to verify a fill price or check if a limit order is still open.
    pub fn query_order(&self, order_id: u64) -> OrderResult {
        let params: Vec<(&str, String)> = vec![
            ("symbol",    self.symbol.clone()),
            ("orderId",   order_id.to_string()),
            ("timestamp", now_millis()),
        ];

        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{ORDER_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .get(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        parse_order_response(response)
    }

    /// Cancel an open order. Returns error if already filled or cancelled.
    pub fn cancel_order(&self, order_id: u64) -> OrderResult {
        let params: Vec<(&str, String)> = vec![
            ("symbol",    self.symbol.clone()),
            ("orderId",   order_id.to_string()),
            ("timestamp", now_millis()),
        ];

        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{ORDER_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .delete(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        parse_order_response(response)
    }

    // -----------------------------------------------------------------------
    // Account
    // -----------------------------------------------------------------------

    /// Get the balance for a specific asset (e.g. "USDT").
    /// Use this to verify authentication works before placing orders.
    pub fn get_balance(&self, asset: &str) -> BalanceResult {
        let params: Vec<(&str, String)> = vec![
            ("recvWindow", "5000".to_string()),
            ("timestamp",  now_millis()),
        ];

        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{BALANCE_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .get(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        match response {
            Err(e) => BalanceResult::err(format!("Network error: {e}")),
            Ok(resp) => {
                let status = resp.status();
                // Check HTTP status BEFORE parsing — a non-200 body is an error JSON,
                // not a balance list, so parsing as Vec<BalanceEntry> would fail
                if !status.is_success() {
                    let body = resp.text().unwrap_or_else(|_| status.to_string());
                    return BalanceResult::err(format!("HTTP {status}: {body}"));
                }
                match resp.json::<Vec<BalanceEntry>>() {
                    Err(e) => BalanceResult::err(format!("Parse error: {e}")),
                    Ok(entries) => {
                        match entries.into_iter().find(|e| e.asset.eq_ignore_ascii_case(asset)) {
                            None => BalanceResult::err(format!("Asset '{asset}' not found in account")),
                            Some(entry) => {
                                let balance  = entry.balance.parse::<f64>().unwrap_or(0.0);
                                let available = entry.available_balance.parse::<f64>().unwrap_or(0.0);
                                BalanceResult {
                                    success:           true,
                                    asset:             entry.asset,
                                    balance,
                                    available_balance: available,
                                    error_msg:         String::new(),
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Private helpers
// ---------------------------------------------------------------------------

impl ExecutionGateway {
    /// Shared POST logic for market and limit orders.
    fn post_order(&self, params: Vec<(&str, String)>) -> OrderResult {
        let (query_string, signature) = sign_params(&params, &self.api_secret);
        let url = format!("{}{ORDER_PATH}?{query_string}&signature={signature}", self.base_url);

        let response = self.session
            .post(&url)
            .header("X-MBX-APIKEY", &self.api_key)
            .send();

        parse_order_response(response)
    }
}

/// Current time in milliseconds since Unix epoch.
/// Binance requires a fresh timestamp on every signed request.
fn now_millis() -> String {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("System clock error")
        .as_millis()
        .to_string()
}

/// Format quantity without scientific notation.
/// Binance rejects values like "1e-2" — must be "0.01".
fn format_qty(qty: f64) -> String {
    // 8 decimal places covers the smallest BTC increment (0.00100000)
    format!("{:.8}", qty)
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_string()
}

/// Format price without scientific notation.
fn format_price(price: f64) -> String {
    format!("{:.2}", price)
}

/// Parse an HTTP response into an OrderResult.
/// Handles network errors, HTTP error codes, and Binance error payloads.
fn parse_order_response(
    response: Result<reqwest::blocking::Response, reqwest::Error>,
) -> OrderResult {
    match response {
        Err(e) => OrderResult::err(format!("Network error: {e}")),
        Ok(resp) => {
            let http_status = resp.status();

            match resp.json::<OrderResponse>() {
                Err(e) => OrderResult::err(format!("Parse error (HTTP {http_status}): {e}")),
                Ok(data) => {
                    // Binance returns non-200 with a `msg` field on errors
                    if !http_status.is_success() {
                        let msg = data.msg.unwrap_or_else(|| format!("HTTP {http_status}"));
                        let code = data.code.unwrap_or(0);
                        return OrderResult::err(format!("Exchange error {code}: {msg}"));
                    }

                    OrderResult {
                        success:      true,
                        order_id:     data.order_id.unwrap_or(0),
                        symbol:       data.symbol.unwrap_or_default(),
                        side:         data.side.unwrap_or_default(),
                        status:       data.status.unwrap_or_default(),
                        orig_qty:     data.orig_qty.unwrap_or_default(),
                        executed_qty: data.executed_qty.unwrap_or_default(),
                        avg_price:    data.avg_price.unwrap_or_default(),
                        error_msg:    String::new(),
                    }
                }
            }
        }
    }
}
