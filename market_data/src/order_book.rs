use std::collections::BTreeMap;
use rust_decimal::Decimal;
use rust_decimal::prelude::*;

/// In-memory local order book.
///
/// Uses BTreeMap<Decimal, Decimal> (price -> qty) for both sides:
///   - bids: ascending storage, iterated in reverse for best-first (highest price)
///   - asks: ascending storage, iterated forward for best-first (lowest price)
///
/// Decimal is used instead of f64 to avoid floating-point rounding errors
/// on price arithmetic — critical in a trading system.
pub struct LocalOrderBook {
    pub bids: BTreeMap<Decimal, Decimal>,
    pub asks: BTreeMap<Decimal, Decimal>,
    pub last_update_id: u64,

    /// True once the snapshot+delta synchronisation is complete.
    /// The strategy must only act when this is true.
    pub synced: bool,
}

impl Default for LocalOrderBook {
    fn default() -> Self {
        Self::new()
    }
}

impl LocalOrderBook {
    pub fn new() -> Self {
        Self {
            bids: BTreeMap::new(),
            asks: BTreeMap::new(),
            last_update_id: 0,
            synced: false,
        }
    }

    // -----------------------------------------------------------------------
    // Core update logic
    // -----------------------------------------------------------------------

    /// Apply one side of a depth update.
    /// Binance rule: qty == "0" means remove the price level entirely.
    fn apply_side(book: &mut BTreeMap<Decimal, Decimal>, updates: &[[String; 2]]) {
        for [price_str, qty_str] in updates {
            let price = match price_str.parse::<Decimal>() {
                Ok(p) => p,
                Err(_) => continue,
            };
            let qty = match qty_str.parse::<Decimal>() {
                Ok(q) => q,
                Err(_) => continue,
            };

            if qty.is_zero() {
                book.remove(&price);
            } else {
                book.insert(price, qty);
            }
        }
    }

    /// Apply a full depth update (both sides) and advance the sequence cursor.
    pub fn apply_update(
        &mut self,
        bids: &[[String; 2]],
        asks: &[[String; 2]],
        final_update_id: u64,
    ) {
        Self::apply_side(&mut self.bids, bids);
        Self::apply_side(&mut self.asks, asks);
        self.last_update_id = final_update_id;
    }

    /// Clear the book and reset all state.
    /// Called before every reconnect attempt so stale data never leaks through.
    pub fn reset(&mut self) {
        self.bids.clear();
        self.asks.clear();
        self.last_update_id = 0;
        self.synced = false;
    }

    // -----------------------------------------------------------------------
    // Read accessors
    // -----------------------------------------------------------------------

    /// Best bid = highest price a buyer will pay = last (max) key in BTreeMap
    pub fn best_bid(&self) -> Option<(f64, f64)> {
        self.bids.iter().next_back().map(|(p, q)| {
            (p.to_f64().unwrap_or(0.0), q.to_f64().unwrap_or(0.0))
        })
    }

    /// Best ask = lowest price a seller will accept = first (min) key in BTreeMap
    pub fn best_ask(&self) -> Option<(f64, f64)> {
        self.asks.iter().next().map(|(p, q)| {
            (p.to_f64().unwrap_or(0.0), q.to_f64().unwrap_or(0.0))
        })
    }

    /// Top N bids in descending price order (best price first)
    pub fn top_bids(&self, n: usize) -> Vec<(f64, f64)> {
        self.bids
            .iter()
            .rev()
            .take(n)
            .map(|(p, q)| (p.to_f64().unwrap_or(0.0), q.to_f64().unwrap_or(0.0)))
            .collect()
    }

    /// Top N asks in ascending price order (best price first)
    pub fn top_asks(&self, n: usize) -> Vec<(f64, f64)> {
        self.asks
            .iter()
            .take(n)
            .map(|(p, q)| (p.to_f64().unwrap_or(0.0), q.to_f64().unwrap_or(0.0)))
            .collect()
    }
}
