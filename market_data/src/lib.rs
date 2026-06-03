use pyo3::prelude::*;
use std::sync::{Arc, RwLock};

mod models;
mod order_book;
mod websocket;

use order_book::LocalOrderBook;

// ---------------------------------------------------------------------------
// MarketDataFeed — Python-facing class
// ---------------------------------------------------------------------------
// Wraps LocalOrderBook behind Arc<RwLock<>> so it is safely shared between
// the Python thread (reading) and the Rust WebSocket thread (writing).
// ---------------------------------------------------------------------------

#[pyclass]
pub struct MarketDataFeed {
    symbol: String,
    book:   Arc<RwLock<LocalOrderBook>>,
}

#[pymethods]
impl MarketDataFeed {
    #[new]
    pub fn new(symbol: &str) -> Self {
        MarketDataFeed {
            symbol: symbol.to_uppercase(),
            book:   Arc::new(RwLock::new(LocalOrderBook::new())),
        }
    }

    /// Start the live WebSocket feed in a background Rust thread.
    /// Returns immediately — use is_synced() to know when data is ready.
    pub fn connect(&self) {
        let book   = Arc::clone(&self.book);
        let symbol = self.symbol.clone();
        websocket::start_feed(symbol, book);
    }

    /// The trading symbol this feed tracks (e.g. "BTCUSDT")
    pub fn symbol(&self) -> &str {
        &self.symbol
    }

    /// True once the snapshot+delta synchronisation has completed.
    /// Strategy logic should only run when this returns true.
    pub fn is_synced(&self) -> bool {
        self.book.read().expect("RwLock poisoned").synced
    }

    /// Best bid as (price, qty). Returns None if the book is empty.
    pub fn get_best_bid(&self) -> Option<(f64, f64)> {
        self.book.read().expect("RwLock poisoned").best_bid()
    }

    /// Best ask as (price, qty). Returns None if the book is empty.
    pub fn get_best_ask(&self) -> Option<(f64, f64)> {
        self.book.read().expect("RwLock poisoned").best_ask()
    }

    /// Top `depth` bid levels as [(price, qty), ...], best price first.
    pub fn get_bids(&self, depth: usize) -> Vec<(f64, f64)> {
        self.book.read().expect("RwLock poisoned").top_bids(depth)
    }

    /// Top `depth` ask levels as [(price, qty), ...], best price first.
    pub fn get_asks(&self, depth: usize) -> Vec<(f64, f64)> {
        self.book.read().expect("RwLock poisoned").top_asks(depth)
    }

    /// (bid_level_count, ask_level_count) — useful for monitoring book depth
    pub fn level_count(&self) -> (usize, usize) {
        let book = self.book.read().expect("RwLock poisoned");
        (book.bids.len(), book.asks.len())
    }
}

// ---------------------------------------------------------------------------
// Module registration
// ---------------------------------------------------------------------------

#[pymodule]
fn market_data(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<MarketDataFeed>()?;
    Ok(())
}
