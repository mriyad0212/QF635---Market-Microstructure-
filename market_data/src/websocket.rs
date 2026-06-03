use std::collections::VecDeque;
use std::sync::{Arc, RwLock};

use futures_util::StreamExt;
use tokio_tungstenite::{connect_async, tungstenite::Message};

use crate::models::{DepthSnapshot, DepthUpdate};
use crate::order_book::LocalOrderBook;

// Public high-frequency market data streams must use /public/ws/ per 2026 Binance routing rules.
// Legacy /ws/ path may drop data or fail entirely.
const WS_BASE:   &str = "wss://fstream.binance.com/public/ws";
const REST_BASE: &str = "https://fapi.binance.com/fapi/v1/depth";

// ---------------------------------------------------------------------------
// Public entry point — called from Python via feed.connect()
// ---------------------------------------------------------------------------

/// Spawns an OS thread with its own tokio runtime.
/// The async feed loop runs completely independently of Python's GIL.
pub fn start_feed(symbol: String, book: Arc<RwLock<LocalOrderBook>>) {
    std::thread::spawn(move || {
        let rt = tokio::runtime::Runtime::new()
            .expect("Failed to create tokio runtime");
        rt.block_on(run_with_reconnect(symbol, book));
    });
}

// ---------------------------------------------------------------------------
// Reconnect wrapper
// ---------------------------------------------------------------------------

async fn run_with_reconnect(symbol: String, book: Arc<RwLock<LocalOrderBook>>) {
    loop {
        match run_once(&symbol, &book).await {
            Ok(_)  => tracing::warn!("[{}] Feed ended cleanly, reconnecting...", symbol),
            Err(e) => tracing::error!("[{}] Feed error: {e}, reconnecting in 3s...", symbol),
        }

        // Reset the book before the next attempt so stale levels never leak through
        book.write().expect("RwLock poisoned").reset();

        tokio::time::sleep(tokio::time::Duration::from_secs(3)).await;
    }
}

// ---------------------------------------------------------------------------
// Single connection attempt
// Implements the Binance-specified snapshot+delta sync algorithm exactly.
// ---------------------------------------------------------------------------

async fn run_once(
    symbol: &str,
    book: &Arc<RwLock<LocalOrderBook>>,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {

    // ------------------------------------------------------------------
    // Step 1: Open WebSocket
    // ------------------------------------------------------------------
    let stream = format!("{}@depth@100ms", symbol.to_lowercase());
    let url    = format!("{}/{}", WS_BASE, stream);

    tracing::info!("[{}] Connecting to {}", symbol, url);

    let (ws_stream, _) = connect_async(&url).await?;
    let (_, mut reader) = ws_stream.split();

    // ------------------------------------------------------------------
    // Step 2: Buffer the first 10 messages before fetching the snapshot.
    //
    // Why: the REST snapshot takes ~100ms round-trip. If we fetch it first
    // and then open the WS, we will have missed events between the snapshot
    // and the WS connect. By opening the WS first and buffering, we
    // guarantee our buffer overlaps with the snapshot's update ID.
    // ------------------------------------------------------------------
    let mut buffer: VecDeque<DepthUpdate> = VecDeque::new();

    for _ in 0..10 {
        match reader.next().await {
            Some(Ok(Message::Text(text))) => {
                if let Ok(update) = serde_json::from_str::<DepthUpdate>(&text) {
                    buffer.push_back(update);
                }
            }
            Some(Err(e)) => return Err(e.into()),
            None         => return Ok(()), // connection closed
            _            => {}             // ping/pong/binary — ignore
        }
    }

    // ------------------------------------------------------------------
    // Step 3: Fetch REST snapshot
    // ------------------------------------------------------------------
    let snapshot = fetch_snapshot(symbol).await?;
    let snap_id  = snapshot.last_update_id;
    tracing::info!("[{}] Snapshot fetched: lastUpdateId={}", symbol, snap_id);

    // ------------------------------------------------------------------
    // Step 4: Apply snapshot to the book
    // ------------------------------------------------------------------
    {
        let mut b = book.write().expect("RwLock poisoned");
        b.apply_update(&snapshot.bids, &snapshot.asks, snap_id);
    }

    // ------------------------------------------------------------------
    // Step 5: Drain buffer — find sync point
    //
    // Binance rules:
    //   a) Drop any buffered event where event.u <= snap_id  (stale)
    //   b) The first event where event.U <= snap_id+1 <= event.u
    //      is the "bridge" — apply it and mark the book as synced
    // ------------------------------------------------------------------
    let mut synced = false;

    while let Some(update) = buffer.pop_front() {
        // (a) Drop stale events
        if update.final_update_id <= snap_id {
            continue;
        }
        // (b) Find bridge event
        if update.first_update_id <= snap_id + 1
            && snap_id + 1 <= update.final_update_id
        {
            let mut b = book.write().expect("RwLock poisoned");
            b.apply_update(&update.bids, &update.asks, update.final_update_id);
            b.synced = true;
            synced   = true;
            tracing::info!(
                "[{}] Order book synced (from buffer) at update_id={}",
                symbol, update.final_update_id
            );
            break;
        }
    }

    // ------------------------------------------------------------------
    // Step 6: Live stream loop
    //
    // Two phases:
    //   A) If not yet synced (bridge event wasn't in the buffer),
    //      keep looking for the bridge in the live stream.
    //   B) Once synced, apply every event after validating the pu chain.
    //      If the chain breaks => sequence gap => return Err => reconnect.
    // ------------------------------------------------------------------
    while let Some(msg) = reader.next().await {
        let text = match msg? {
            Message::Text(t)  => t,
            Message::Close(_) => return Ok(()),
            _                 => continue, // ping/pong/binary
        };

        let update: DepthUpdate = serde_json::from_str(&text)?;

        if !synced {
            // Phase A: still hunting for the bridge event in the live stream
            if update.final_update_id <= snap_id {
                continue; // stale
            }
            if update.first_update_id <= snap_id + 1
                && snap_id + 1 <= update.final_update_id
            {
                let mut b = book.write().expect("RwLock poisoned");
                b.apply_update(&update.bids, &update.asks, update.final_update_id);
                b.synced = true;
                synced   = true;
                tracing::info!(
                    "[{}] Order book synced (from live stream) at update_id={}",
                    symbol, update.final_update_id
                );
            }
            continue;
        }

        // Phase B: synced — validate the pu chain on every message
        let expected_prev = book.read().expect("RwLock poisoned").last_update_id;

        if update.prev_final_update_id != expected_prev {
            tracing::error!(
                "[{}] Sequence gap! expected_prev={} got pu={}. Reconnecting...",
                symbol, expected_prev, update.prev_final_update_id
            );
            return Err(format!(
                "sequence gap: expected_prev={expected_prev} got pu={}",
                update.prev_final_update_id
            ).into());
        }

        book.write()
            .expect("RwLock poisoned")
            .apply_update(&update.bids, &update.asks, update.final_update_id);
    }

    Ok(())
}

// ---------------------------------------------------------------------------
// REST snapshot fetch
// ---------------------------------------------------------------------------

async fn fetch_snapshot(
    symbol: &str,
) -> Result<DepthSnapshot, Box<dyn std::error::Error + Send + Sync>> {
    let url = format!(
        "{}?symbol={}&limit=1000",
        REST_BASE,
        symbol.to_uppercase()
    );

    let response = reqwest::get(&url).await?;
    let snapshot = response.json::<DepthSnapshot>().await?;
    Ok(snapshot)
}
