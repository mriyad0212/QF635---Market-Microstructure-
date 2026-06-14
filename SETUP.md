# Setup Guide

## Prerequisites

| Tool | Version | Download |
|------|---------|----------|
| Python | 3.9 or newer | https://python.org |
| Rust | latest stable | https://rustup.rs |

Verify after installing:
```bash
python --version   # 3.9+ (code targets 3.9; the Docker image uses 3.11)
rustc --version    # 1.70+
cargo --version
```

---

## 1. Clone the repo

```bash
git clone <repo-url>
cd <repo-folder>
```

---

## 2. Create and activate virtual environment

**Windows:**
```powershell
python -m venv .venv
.\.venv\Scripts\activate
```

**Mac / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

---

## 3. Install Python dependencies

```bash
pip install -r requirements.txt
```

---

## 4. Compile the Rust modules

Each person must compile locally — compiled binaries are not committed to the repo.

```bash
cd market_data
python -m maturin develop
cd ..

cd aggregator
python -m maturin develop
cd ..

cd execution
python -m maturin develop
cd ..
```

This takes ~1-2 minutes on first run (downloads Rust dependencies), ~20 seconds on subsequent runs.

---

## 5. Set up your API credentials

Create a `vault/` folder inside the project root and add your keys:

```
project-root/
└── vault/
    └── secret_file.txt    <-- create this file
```

Contents of `secret_file.txt`:
```
API_KEY=your_testnet_api_key_here
API_SECRET=your_testnet_api_secret_here
```

Get testnet keys from: https://testnet.binancefuture.com

> **Important:** `vault/` is listed in `.gitignore` — it will never be committed. Never rename or move the `.gitignore` file.

---

## 6. Run the application

For the local presentation demo with no exchange keys:

```bash
docker compose up --build
```

Then open:

```text
http://localhost:8052
```

The Docker demo runs a BTC/ETH/SOL live price simulator and the dashboard in
separate containers, sharing `./state` for dashboard snapshots and structured
logs.

For live Binance Futures testnet trading:

```bash
python main.py --mode live
```

(Use `python main.py --mode demo` for the random local simulator with no API keys.)

You should see:
```
API credentials loaded.
Waiting for order book sync...
Order book synced. Entering market state loop.
mid=66,500.00  spread=0.1000  micro=66,500.05  imb=0.76
...
```

Press **Ctrl+C** to stop.

---

## Recompiling after Rust changes

Whenever a `.rs` file is edited, recompile before running:

```bash
cd market_data && python -m maturin develop && cd ..
```

Python files (`main.py`, `strategies/`, `engine/`, `risk/`, ...) can be edited and run directly, no recompile needed.

---

## Recommended IDEs

| Language | IDE |
|----------|-----|
| Python | PyCharm |
| Rust | RustRover (free for non-commercial use) |

Set PyCharm's Python interpreter to `.venv/Scripts/python.exe` inside the project folder.
