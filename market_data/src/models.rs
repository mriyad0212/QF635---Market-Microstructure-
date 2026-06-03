use serde::Deserialize;

/// Raw depth update from Binance WebSocket @depth stream.
/// Field names match Binance's JSON field names exactly.
/// Reference: https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Diff-Book-Depth-Streams
#[derive(Debug, Deserialize, Clone)]
pub struct DepthUpdate {
    /// Event time (milliseconds)
    #[serde(rename = "E")]
    pub event_time: u64,

    /// Transaction time (milliseconds) — use this for consistency with REST snapshot
    #[serde(rename = "T")]
    pub transaction_time: u64,

    /// Trading symbol (e.g. "BTCUSDT")
    #[serde(rename = "s")]
    pub symbol: String,

    /// First update ID in this batch
    #[serde(rename = "U")]
    pub first_update_id: u64,

    /// Final update ID in this batch
    #[serde(rename = "u")]
    pub final_update_id: u64,

    /// Final update ID of the **previous** batch — used for sequence validation
    /// Rule: this must equal the previous message's `final_update_id`, otherwise restart
    #[serde(rename = "pu")]
    pub prev_final_update_id: u64,

    /// Bid updates: each entry is [price_string, qty_string]
    /// qty = "0" means remove the price level
    #[serde(rename = "b")]
    pub bids: Vec<[String; 2]>,

    /// Ask updates: each entry is [price_string, qty_string]
    #[serde(rename = "a")]
    pub asks: Vec<[String; 2]>,
}

/// REST depth snapshot from GET /fapi/v1/depth
/// Used once during the snapshot+delta sync bootstrap
#[derive(Debug, Deserialize)]
pub struct DepthSnapshot {
    /// The update ID this snapshot was taken at — critical for filtering buffered WS events
    #[serde(rename = "lastUpdateId")]
    pub last_update_id: u64,

    /// Full bid side: [[price, qty], ...]
    pub bids: Vec<[String; 2]>,

    /// Full ask side: [[price, qty], ...]
    pub asks: Vec<[String; 2]>,
}
