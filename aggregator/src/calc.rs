use pyo3::prelude::*;

// ---------------------------------------------------------------------------
// MarketState — the output of one aggregation tick
// ---------------------------------------------------------------------------

#[pyclass]
#[derive(Clone)]
pub struct MarketState {
    /// Mid-price: simple average of best bid and best ask
    #[pyo3(get)]
    pub mid: f64,

    /// Spread: best ask minus best bid (cost of a round-trip)
    #[pyo3(get)]
    pub spread: f64,

    /// Microprice (weighted mid): weights the mid towards whichever side
    /// has less liquidity at the top of book.
    /// Formula: (bid_price * ask_qty + ask_price * bid_qty) / (bid_qty + ask_qty)
    /// This is a better fair-value estimate than plain mid for market making.
    #[pyo3(get)]
    pub microprice: f64,

    /// Book imbalance over top N levels: bid_qty / (bid_qty + ask_qty)
    /// 0.0 = all ask pressure (bearish), 1.0 = all bid pressure (bullish), 0.5 = balanced
    #[pyo3(get)]
    pub book_imbalance: f64,

    /// Exchange timestamp in milliseconds (passed through from market data)
    #[pyo3(get)]
    pub timestamp_ms: u64,

    /// False if the book was empty — caller should skip strategy logic
    #[pyo3(get)]
    pub is_valid: bool,
}

#[pymethods]
impl MarketState {
    fn __repr__(&self) -> String {
        if !self.is_valid {
            return "MarketState(is_valid=False)".to_string();
        }
        format!(
            "MarketState(mid={:.2}, spread={:.4}, microprice={:.2}, imbalance={:.3})",
            self.mid, self.spread, self.microprice, self.book_imbalance
        )
    }
}

// ---------------------------------------------------------------------------
// Aggregator — stateless metric calculator
// ---------------------------------------------------------------------------

#[pyclass]
pub struct Aggregator {
    /// How many price levels to include when computing book imbalance
    depth_levels: usize,
}

#[pymethods]
impl Aggregator {
    #[new]
    pub fn new(depth_levels: usize) -> Self {
        Aggregator { depth_levels }
    }

    /// Compute a MarketState from a snapshot of the order book.
    ///
    /// bids: Vec of (price, qty), descending order (best bid first)
    /// asks: Vec of (price, qty), ascending order (best ask first)
    /// timestamp_ms: exchange event time in milliseconds
    pub fn compute(
        &self,
        bids: Vec<(f64, f64)>,
        asks: Vec<(f64, f64)>,
        timestamp_ms: u64,
    ) -> MarketState {
        // Guard: can't compute anything without at least one level on each side
        if bids.is_empty() || asks.is_empty() {
            return MarketState {
                mid: 0.0,
                spread: 0.0,
                microprice: 0.0,
                book_imbalance: 0.5,
                timestamp_ms,
                is_valid: false,
            };
        }

        let (best_bid_price, best_bid_qty) = bids[0];
        let (best_ask_price, best_ask_qty) = asks[0];

        // --- Mid and spread ---
        let mid    = (best_bid_price + best_ask_price) / 2.0;
        let spread =  best_ask_price - best_bid_price;

        // --- Microprice ---
        // Intuition: if there is more size on the ask, price is likely to move up
        // (buyers need to hit higher levels), so we shade the mid upward.
        let total_top_qty = best_bid_qty + best_ask_qty;
        let microprice = if total_top_qty > 0.0 {
            (best_bid_price * best_ask_qty + best_ask_price * best_bid_qty) / total_top_qty
        } else {
            mid
        };

        // --- Book imbalance over top N levels ---
        let n = self.depth_levels.min(bids.len()).min(asks.len());
        let bid_qty: f64 = bids[..n].iter().map(|(_, q)| q).sum();
        let ask_qty: f64 = asks[..n].iter().map(|(_, q)| q).sum();
        let total_qty = bid_qty + ask_qty;
        let book_imbalance = if total_qty > 0.0 {
            bid_qty / total_qty
        } else {
            0.5
        };

        MarketState {
            mid,
            spread,
            microprice,
            book_imbalance,
            timestamp_ms,
            is_valid: true,
        }
    }
}
