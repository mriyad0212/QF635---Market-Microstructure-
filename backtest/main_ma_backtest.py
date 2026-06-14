"""
Compatibility wrapper.

The old MA-specific runner has been replaced by the configurable strategy
runner. Existing commands still work:

    python backtest/main_ma_backtest.py --strategy all
"""

from __future__ import annotations

import sys
from pathlib import Path

CURRENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CURRENT_DIR))

from main_strategy_backtest import main


if __name__ == "__main__":
    main()
