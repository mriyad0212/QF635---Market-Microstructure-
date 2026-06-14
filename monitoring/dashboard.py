from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

# Allow `python monitoring/dashboard.py` from the repo root: put the project root
# on the path so the first-party packages (engine, monitoring) resolve.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dash import Dash, dcc, html
from dash.dependencies import Input, Output
import pandas as pd
import plotly.graph_objects as go

from engine.logging_config import get_log_file, read_recent_jsonl, setup_logging


STATE_DIR = Path(__file__).resolve().parents[1] / "state"
DASHBOARD_FILE = STATE_DIR / "dashboard_state.json"
KILL_SWITCH_FILE = STATE_DIR / "kill_switch_state.json"
EXIT_PROGRAM_FILE = STATE_DIR / "exit_program_state.json"
LOG_FILE = get_log_file()
UPDATE_INTERVAL_MS = 1000
STALE_AFTER_SECONDS = 5
LOG_ROWS = 30

last_seen_timestamp = None
last_change_time = time.time()

app = Dash(__name__)

app.index_string = """
<!DOCTYPE html>
<html>
<head>
    {%metas%}
    <title>{%title%}</title>
    {%favicon%}
    {%css%}
    <style>
        @keyframes flash {
            0% { opacity: 1; }
            50% { opacity: 0.25; }
            100% { opacity: 1; }
        }
    </style>
</head>
<body>
    {%app_entry%}
    <footer>
        {%config%}
        {%scripts%}
        {%renderer%}
    </footer>
</body>
</html>
"""

BG_COLOR = "#0B0F19"
PANEL_COLOR = "#151D30"
HEADER_COLOR = "#202B3D"
TEXT_MAIN = "#F1F5F9"
TEXT_MUTED = "#94A3B8"
GRID_COLOR = "#1E293B"
POSITIVE = "#4ADE80"
NEGATIVE = "#F87171"
EQUITY_ACCENT = "#3B82F6"

CARD_STYLE = {
    "backgroundColor": PANEL_COLOR,
    "color": TEXT_MAIN,
    "padding": "20px",
    "borderRadius": "12px",
    "textAlign": "center",
    "flex": "1",
    "margin": "10px",
    "boxShadow": "0 10px 15px -3px rgba(0,0,0,0.3)",
    "fontFamily": "Segoe UI, -apple-system, Arial",
    "border": "1px solid #334155",
}


def signal_color(value):
    try:
        value = float(value)
        if value > 0:
            return POSITIVE
        if value < 0:
            return NEGATIVE
    except Exception:
        pass
    return TEXT_MAIN


def get_equity_card_style():
    style = CARD_STYLE.copy()
    style["borderTop"] = f"3px solid {EQUITY_ACCENT}"
    style["boxShadow"] = "0 0 12px rgba(59,130,246,0.18)"
    return style


def get_neutral_card_style():
    return CARD_STYLE.copy()


def get_value_style(value, force_negative=False):
    try:
        numeric_value = float(value)
    except Exception:
        numeric_value = 0.0

    color = NEGATIVE if force_negative and numeric_value != 0 else signal_color(numeric_value)

    return {
        "color": color,
        "fontSize": "32px",
        "fontWeight": "700",
    }


def load_state() -> dict:
    if not DASHBOARD_FILE.exists() or DASHBOARD_FILE.stat().st_size == 0:
        return {"timestamp": "-", "summary": {}, "positions": [], "orders": [], "analytics": {}}

    try:
        with open(DASHBOARD_FILE, "r") as file:
            return json.load(file)
    except Exception:
        return {"timestamp": "READ_ERROR", "summary": {}, "positions": [], "orders": [], "analytics": {}}


def load_kill_switch_state() -> dict:
    if not KILL_SWITCH_FILE.exists() or KILL_SWITCH_FILE.stat().st_size == 0:
        return {"active": False, "updated_at": "-"}

    try:
        with open(KILL_SWITCH_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except Exception:
        return {"active": True, "updated_at": "READ_ERROR"}


def write_kill_switch_state(active: bool) -> None:
    payload = {
        "active": active,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    KILL_SWITCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = KILL_SWITCH_FILE.with_suffix(KILL_SWITCH_FILE.suffix + ".tmp")

    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2)

    os.replace(temp_path, KILL_SWITCH_FILE)


def write_exit_program_state(active: bool) -> None:
    payload = {
        "active": active,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    EXIT_PROGRAM_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = EXIT_PROGRAM_FILE.with_suffix(EXIT_PROGRAM_FILE.suffix + ".tmp")

    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2)

    os.replace(temp_path, EXIT_PROGRAM_FILE)


def format_money(value: float) -> str:
    return f"{value:,.2f}"


def format_pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def metric_card(label: str, value_id: str, card_id: str):
    return html.Div(
        id=card_id,
        style=CARD_STYLE,
        children=[
            html.Div(
                label,
                style={
                    "color": TEXT_MUTED,
                    "fontSize": "11px",
                    "textTransform": "uppercase",
                    "letterSpacing": "0.04em",
                },
            ),
            html.Div(
                id=value_id,
                style={
                    "color": TEXT_MAIN,
                    "fontSize": "32px",
                    "fontWeight": "700",
                },
            ),
        ],
    )


app.layout = html.Div(
    style={
        "backgroundColor": BG_COLOR,
        "minHeight": "100vh",
        "padding": "24px",
        "fontFamily": "Segoe UI, Arial, sans-serif",
        "color": TEXT_MAIN,
    },
    children=[
        html.Div(
            style={"maxWidth": "1500px", "margin": "0 auto"},
            children=[
                html.Div(id="risk-breach-banner", style={"display": "none"}),
                html.Div(
                    style={
                        "display": "flex",
                        "justifyContent": "space-between",
                        "alignItems": "baseline",
                        "marginBottom": "16px",
                    },
                    children=[
                        html.H1(
                            "QF635 Strategy Dashboard",
                            style={"fontSize": "26px", "margin": "0"},
                        ),
                        html.Div(
                            children=[
                                html.Div(
                                    id="last-update",
                                    style={"color": TEXT_MUTED, "fontSize": "13px"},
                                ),
                                html.Div(
                                    id="stale-alert",
                                    style={"display": "none"},
                                ),
                                html.Div(
                                    style={
                                        "display": "flex",
                                        "alignItems": "center",
                                        "justifyContent": "flex-end",
                                        "gap": "10px",
                                        "marginTop": "10px",
                                    },
                                    children=[
                                        html.Div(
                                            id="kill-switch-status",
                                            style={"color": TEXT_MUTED, "fontSize": "13px"},
                                        ),
                                        html.Button(
                                            "Stop Trading",
                                            id="kill-switch-button",
                                            n_clicks=0,
                                            style={
                                                "backgroundColor": NEGATIVE,
                                                "color": "#FFFFFF",
                                                "border": "none",
                                                "borderRadius": "6px",
                                                "padding": "9px 14px",
                                                "fontWeight": "700",
                                                "cursor": "pointer",
                                            },
                                        ),
                                        html.Button(
                                            "Kill Switch",
                                            id="exit-program-button",
                                            n_clicks=0,
                                            style={
                                                "backgroundColor": "#991B1B",
                                                "color": "#FFFFFF",
                                                "border": "none",
                                                "borderRadius": "6px",
                                                "padding": "9px 14px",
                                                "fontWeight": "700",
                                                "cursor": "pointer",
                                            },
                                        ),
                                    ],
                                ),
                                html.Div(id="kill-switch-write-result", style={"display": "none"}),
                                html.Div(id="exit-program-write-result", style={"display": "none"}),
                            ]
                        ),
                    ],
                ),
                html.Div(
                    style={
                        "display": "flex",
                        "gap": "12px",
                        "marginBottom": "16px",
                        "flexWrap": "wrap",
                    },
                    children=[
                        metric_card("Equity", "equity-card", "equity-container"),
                        metric_card("Total PnL", "total-pnl-card", "total-pnl-container"),
                        metric_card("Realized PnL", "realized-pnl-card", "realized-pnl-container"),
                        metric_card("Unrealized PnL", "unrealized-pnl-card", "unrealized-pnl-container"),
                        metric_card("Max Drawdown", "max-dd-card", "max-dd-container"),
                        metric_card("Max Drawdown %", "max-dd-pct-card", "max-dd-pct-container"),
                    ],
                ),
                html.Div(
                    style={
                        "display": "flex",
                        "gap": "16px",
                        "marginBottom": "16px",
                        "alignItems": "stretch",
                    },
                    children=[
                        html.Div(
                            style={
                                "backgroundColor": PANEL_COLOR,
                                "border": f"1px solid {GRID_COLOR}",
                                "borderRadius": "8px",
                                "padding": "14px",
                                "flex": "1",
                                "minWidth": "0",
                            },
                            children=[
                                html.H2(
                                    "Equity Curve",
                                    style={"fontSize": "18px", "margin": "0 0 10px 0"},
                                ),
                                dcc.Graph(
                                    id="equity-chart",
                                    config={"displayModeBar": False},
                                    style={"height": "320px"},
                                ),
                            ],
                        ),
                        html.Div(
                            style={
                                "backgroundColor": PANEL_COLOR,
                                "border": f"1px solid {GRID_COLOR}",
                                "borderRadius": "8px",
                                "padding": "14px",
                                "width": "360px",
                            },
                            children=[
                                html.H2(
                                    "Strategy Analytics",
                                    style={"fontSize": "18px", "margin": "0 0 10px 0"},
                                ),
                                html.Div(id="strategy-analytics"),
                            ],
                        ),
                    ],
                ),
                html.Div(
                    style={
                        "backgroundColor": PANEL_COLOR,
                        "border": f"1px solid {GRID_COLOR}",
                        "borderRadius": "8px",
                        "padding": "14px",
                        "marginBottom": "16px",
                    },
                    children=[
                        html.Div(
                            style={"display": "flex", "justifyContent": "space-between",
                                   "alignItems": "baseline", "marginBottom": "10px"},
                            children=[
                                html.H2("Risk & Exposure",
                                        style={"fontSize": "18px", "margin": "0"}),
                                html.Div(id="risk-as-of",
                                         style={"color": TEXT_MUTED, "fontSize": "12px"}),
                            ],
                        ),
                        html.Div(id="risk-metrics"),
                        html.H3("Risk-Limit Utilization",
                                style={"fontSize": "13px", "color": TEXT_MUTED,
                                       "margin": "16px 0 8px 0", "textTransform": "uppercase",
                                       "letterSpacing": "0.04em"}),
                        html.Div(id="risk-limit-gauges"),
                        html.H3("Latency / Throughput",
                                style={"fontSize": "13px", "color": TEXT_MUTED,
                                       "margin": "16px 0 8px 0", "textTransform": "uppercase",
                                       "letterSpacing": "0.04em"}),
                        html.Div(id="latency-row"),
                    ],
                ),
                html.Div(
                    style={
                        "backgroundColor": PANEL_COLOR,
                        "border": f"1px solid {GRID_COLOR}",
                        "borderRadius": "8px",
                        "padding": "14px",
                        "marginBottom": "16px",
                    },
                    children=[
                        html.H2("Quoting & Inventory",
                                style={"fontSize": "18px", "margin": "0 0 10px 0"}),
                        html.Div(id="quoting-detail"),
                        html.H3("Inventory by Symbol",
                                style={"fontSize": "13px", "color": TEXT_MUTED,
                                       "margin": "16px 0 8px 0", "textTransform": "uppercase",
                                       "letterSpacing": "0.04em"}),
                        html.Div(id="inventory-rows"),
                        html.H3("Fill Quality — Markout (adverse selection)",
                                style={"fontSize": "13px", "color": TEXT_MUTED,
                                       "margin": "16px 0 8px 0", "textTransform": "uppercase",
                                       "letterSpacing": "0.04em"}),
                        html.Div(id="markout-row"),
                        html.H3("Cost to Flatten Now — market impact",
                                style={"fontSize": "13px", "color": TEXT_MUTED,
                                       "margin": "16px 0 8px 0", "textTransform": "uppercase",
                                       "letterSpacing": "0.04em"}),
                        html.Div(id="liquidation-row"),
                    ],
                ),
                html.Div(
                    style={
                        "backgroundColor": PANEL_COLOR,
                        "border": f"1px solid {GRID_COLOR}",
                        "borderRadius": "8px",
                        "padding": "14px",
                        "marginBottom": "16px",
                    },
                    children=[
                        html.H2(
                            "Live Positions",
                            style={"fontSize": "18px", "margin": "0 0 10px 0"},
                        ),
                        dcc.Graph(
                            id="positions-table",
                            config={"displayModeBar": False},
                            style={"height": "220px"},
                        ),
                    ],
                ),
                html.Div(
                    style={
                        "backgroundColor": PANEL_COLOR,
                        "border": f"1px solid {GRID_COLOR}",
                        "borderRadius": "8px",
                        "padding": "14px",
                        "marginBottom": "16px",
                    },
                    children=[
                        html.H2(
                            "Order History",
                            style={"fontSize": "18px", "margin": "0 0 10px 0"},
                        ),
                        dcc.Graph(
                            id="orders-table",
                            config={"displayModeBar": False},
                            style={"height": "420px"},
                        ),
                    ],
                ),
                html.Div(
                    style={
                        "backgroundColor": PANEL_COLOR,
                        "border": f"1px solid {GRID_COLOR}",
                        "borderRadius": "8px",
                        "padding": "14px",
                    },
                    children=[
                        html.H2(
                            "Structured Logs",
                            style={"fontSize": "18px", "margin": "0 0 10px 0"},
                        ),
                        html.Div(id="logs-panel"),
                    ],
                ),
                dcc.Interval(
                    id="interval-trigger",
                    interval=UPDATE_INTERVAL_MS,
                    n_intervals=0,
                ),
            ],
        )
    ],
)


@app.callback(
    [
        Output("last-update", "children"),
        Output("stale-alert", "children"),
        Output("stale-alert", "style"),
        Output("kill-switch-status", "children"),
        Output("kill-switch-status", "style"),
        Output("kill-switch-button", "children"),
        Output("kill-switch-button", "disabled"),
        Output("kill-switch-button", "style"),

        Output("equity-card", "children"),
        Output("total-pnl-card", "children"),
        Output("realized-pnl-card", "children"),
        Output("unrealized-pnl-card", "children"),
        Output("max-dd-card", "children"),
        Output("max-dd-pct-card", "children"),
        Output("equity-chart", "figure"),
        Output("strategy-analytics", "children"),
        Output("positions-table", "figure"),
        Output("orders-table", "figure"),
        Output("logs-panel", "children"),

        Output("equity-container", "style"),
        Output("total-pnl-container", "style"),
        Output("realized-pnl-container", "style"),
        Output("unrealized-pnl-container", "style"),
        Output("max-dd-container", "style"),
        Output("max-dd-pct-container", "style"),

        Output("equity-card", "style"),
        Output("total-pnl-card", "style"),
        Output("realized-pnl-card", "style"),
        Output("unrealized-pnl-card", "style"),
        Output("max-dd-card", "style"),
        Output("max-dd-pct-card", "style"),
    ],
    Input("interval-trigger", "n_intervals"),
)
def update_dashboard(_):
    global last_seen_timestamp, last_change_time

    state = load_state()
    kill_switch_state = load_kill_switch_state()
    current_timestamp = state.get("timestamp", "-")
    now = time.time()

    if current_timestamp != last_seen_timestamp:
        last_seen_timestamp = current_timestamp
        last_change_time = now

    is_stale = now - last_change_time > STALE_AFTER_SECONDS

    stale_style = {
        "display": "block" if is_stale else "none",
        "color": "#EF4444",
        "fontSize": "13px",
        "fontWeight": "700",
        "marginTop": "4px",
        "animation": "flash 1s infinite",
        "textAlign": "right",
    }

    kill_switch_active = bool(kill_switch_state.get("active", False))
    kill_switch_updated_at = kill_switch_state.get("updated_at", "-")
    kill_switch_status = "Trading stopped" if kill_switch_active else "Trading enabled"
    if kill_switch_active:
        kill_switch_status = f"{kill_switch_status} | {kill_switch_updated_at}"
    kill_switch_button_text = "Start Trading" if kill_switch_active else "Stop Trading"

    kill_switch_status_style = {
        "color": NEGATIVE if kill_switch_active else POSITIVE,
        "fontSize": "13px",
        "fontWeight": "700",
        "animation": "flash 1s infinite" if kill_switch_active else "none",
    }
    kill_switch_button_style = {
        "backgroundColor": POSITIVE if kill_switch_active else NEGATIVE,
        "color": "#FFFFFF",
        "border": "none",
        "borderRadius": "6px",
        "padding": "9px 14px",
        "fontWeight": "700",
        "cursor": "pointer",
        "opacity": 1.0,
    }

    summary = state.get("summary", {})
    positions = state.get("positions", [])
    orders = state.get("orders", [])
    analytics = state.get("analytics", {})

    equity = summary.get("equity", 0.0)
    total_pnl = summary.get("total_pnl", 0.0)
    realized_pnl = summary.get("realized_pnl", 0.0)
    unrealized_pnl = summary.get("unrealized_pnl", 0.0)
    max_drawdown = summary.get("max_drawdown", 0.0)
    max_drawdown_pct = summary.get("max_drawdown_pct", 0.0)
    equity_curve = summary.get("equity_curve", [])

    equity_chart = build_equity_chart(equity_curve, equity)
    analytics_card = build_analytics_card(analytics)
    positions_table = build_positions_table(positions)
    orders_table = build_orders_table(orders)
    logs_panel = build_logs_panel(read_recent_jsonl(LOG_FILE, limit=LOG_ROWS))

    return (
        f"Last update: {current_timestamp}",
        "DATA STALE: no update for more than 5 seconds",
        stale_style,
        kill_switch_status,
        kill_switch_status_style,
        kill_switch_button_text,
        False,
        kill_switch_button_style,

        format_money(equity),
        format_money(total_pnl),
        format_money(realized_pnl),
        format_money(unrealized_pnl),
        format_money(max_drawdown),
        format_pct(max_drawdown_pct),
        equity_chart,
        analytics_card,
        positions_table,
        orders_table,
        logs_panel,

        get_equity_card_style(),
        get_neutral_card_style(),
        get_neutral_card_style(),
        get_neutral_card_style(),
        get_neutral_card_style(),
        get_neutral_card_style(),

        get_value_style(equity),
        get_value_style(total_pnl),
        get_value_style(realized_pnl),
        get_value_style(unrealized_pnl),
        get_value_style(max_drawdown, force_negative=True),
        get_value_style(max_drawdown_pct, force_negative=True),
    )


@app.callback(
    Output("kill-switch-write-result", "children"),
    Input("kill-switch-button", "n_clicks"),
    prevent_initial_call=True,
)
def toggle_trading(n_clicks):
    if not n_clicks:
        return ""

    current_state = load_kill_switch_state()
    next_active = not bool(current_state.get("active", False))
    write_kill_switch_state(active=next_active)

    return "stopped" if next_active else "started"


@app.callback(
    Output("exit-program-write-result", "children"),
    Input("exit-program-button", "n_clicks"),
    prevent_initial_call=True,
)
def request_exit_program(n_clicks):
    if not n_clicks:
        return ""

    write_exit_program_state(active=True)
    return "exit_requested"


def build_analytics_card(analytics: dict):
    if not analytics:
        return html.Div(
            "No analytics published",
            style={"color": TEXT_MUTED, "fontSize": "14px", "paddingTop": "8px"},
        )

    rows = []
    for key, value in analytics.items():
        rows.append(
            html.Div(
                style={
                    "display": "flex",
                    "justifyContent": "space-between",
                    "gap": "14px",
                    "padding": "9px 0",
                    "borderBottom": f"1px solid {GRID_COLOR}",
                },
                children=[
                    html.Div(
                        str(key),
                        style={
                            "color": TEXT_MUTED,
                            "fontSize": "12px",
                            "textTransform": "uppercase",
                        },
                    ),
                    html.Div(
                        format_analytics_value(value),
                        style={
                            "color": TEXT_MAIN,
                            "fontSize": "15px",
                            "fontWeight": "700",
                            "textAlign": "right",
                            "overflowWrap": "anywhere",
                        },
                    ),
                ],
            )
        )

    return rows


def build_equity_chart(equity_curve: list, current_equity: float):
    if not equity_curve:
        equity_curve = [current_equity]

    x_values = list(range(len(equity_curve)))

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=x_values,
            y=equity_curve,
            mode="lines",
            line={"color": EQUITY_ACCENT, "width": 2},
            hovertemplate="Observation %{x}<br>Equity %{y:,.2f}<extra></extra>",
        )
    )

    fig.update_layout(
        margin={"l": 48, "r": 18, "t": 8, "b": 36},
        paper_bgcolor=PANEL_COLOR,
        plot_bgcolor=PANEL_COLOR,
        font={"color": TEXT_MAIN},
        xaxis={
            "title": "Observation",
            "gridcolor": GRID_COLOR,
            "zerolinecolor": GRID_COLOR,
            "color": TEXT_MUTED,
        },
        yaxis={
            "title": "Equity",
            "gridcolor": GRID_COLOR,
            "zerolinecolor": GRID_COLOR,
            "color": TEXT_MUTED,
            "tickformat": ",.2f",
        },
        hovermode="x unified",
    )

    return fig


def build_positions_table(positions: list):
    columns = [
        "symbol", "position", "average_entry_price",
        "mark_price", "realized_pnl", "unrealized_pnl", "symbol_pnl",
    ]

    if not positions:
        df = pd.DataFrame([{column: "-" for column in columns}])
    else:
        df = pd.DataFrame(positions)
        for column in columns:
            if column not in df.columns:
                df[column] = 0.0
        df = df[columns]

    display_names = ["Symbol", "Position", "Entry Price", "MTM Price",
                     "Realized PnL", "Unrealized PnL", "Total PnL"]

    values = []
    for column in columns:
        if column == "symbol":
            values.append(df[column].tolist())
        elif column == "position":
            values.append([format_position(v) for v in df[column]])
        else:
            values.append([format_table_number(v) for v in df[column]])

    font_colors = []
    for column in columns:
        if column in ["position", "realized_pnl", "unrealized_pnl", "symbol_pnl"]:
            font_colors.append([signal_color(v) for v in df[column]])
        elif column == "mark_price":
            font_colors.append([
                mtm_color(row["position"], row["average_entry_price"], row["mark_price"])
                for _, row in df.iterrows()
            ])
        else:
            font_colors.append([TEXT_MAIN] * len(df))

    alignments = ["center", "right", "right", "right", "right", "right", "right"]

    fig = go.Figure(data=[go.Table(
        columnwidth=[1.0, 1.1, 1.2, 1.2, 1.2, 1.2, 1.2],
        header={
            "values": display_names,
            "fill_color": HEADER_COLOR,
            "align": alignments,
            "font": {"color": TEXT_MAIN, "size": 15},
            "line": {"color": GRID_COLOR, "width": 1},
            "height": 40,
        },
        cells={
            "values": values,
            "fill_color": PANEL_COLOR,
            "align": alignments,
            "font": {"color": font_colors, "size": 16},
            "line": {"color": GRID_COLOR, "width": 1},
            "height": 38,
        },
    )])

    fig.update_layout(
        margin={"l": 0, "r": 0, "t": 0, "b": 0},
        paper_bgcolor=PANEL_COLOR,
        plot_bgcolor=PANEL_COLOR,
    )
    return fig


def build_orders_table(orders: list):
    columns = [
        "created_time", "updated_time", "symbol", "side", "status",
        "order_type", "average_filled_price", "filled_quantity",
        "order_id", "canceled_reason",
    ]

    if not orders:
        df = pd.DataFrame([{column: "-" for column in columns}])
    else:
        df = pd.DataFrame(orders)
        for column in columns:
            if column not in df.columns:
                df[column] = "-"
        df = df[columns].tail(20).iloc[::-1]

    display_names = ["Created", "Updated", "Symbol", "Side", "Status", "Type",
                     "Avg Fill", "Filled Qty", "Order ID", "Reason"]

    values = []
    for column in columns:
        if column == "average_filled_price":
            values.append([format_table_number(v) for v in df[column]])
        elif column == "filled_quantity":
            values.append([format_position(v) for v in df[column]])
        elif column == "order_id":
            values.append([format_order_id(v) for v in df[column]])
        else:
            values.append(df[column].tolist())

    font_colors = []
    for column in columns:
        if column == "side":
            font_colors.append([side_color(v) for v in df[column]])
        elif column == "status":
            font_colors.append([status_color(v) for v in df[column]])
        else:
            font_colors.append([TEXT_MAIN] * len(df))

    alignments = ["center", "center", "center", "center", "center",
                  "center", "right", "right", "center", "center"]

    fig = go.Figure(data=[go.Table(
        columnwidth=[1.8, 1.8, 1.0, 0.7, 1.2, 1.0, 1.1, 1.0, 1.6, 1.1],
        header={
            "values": display_names,
            "fill_color": HEADER_COLOR,
            "align": alignments,
            "font": {"color": TEXT_MAIN, "size": 14},
            "line": {"color": GRID_COLOR, "width": 1},
            "height": 40,
        },
        cells={
            "values": values,
            "fill_color": PANEL_COLOR,
            "align": alignments,
            "font": {"color": font_colors, "size": 14},
            "line": {"color": GRID_COLOR, "width": 1},
            "height": 34,
        },
    )])

    fig.update_layout(
        margin={"l": 0, "r": 0, "t": 0, "b": 0},
        paper_bgcolor=PANEL_COLOR,
        plot_bgcolor=PANEL_COLOR,
    )
    return fig


def build_logs_panel(log_rows: list[dict]):
    if not log_rows:
        return html.Div(
            "No structured logs yet",
            style={"color": TEXT_MUTED, "fontSize": "14px", "paddingTop": "8px"},
        )

    rows = []
    for row in reversed(log_rows[-LOG_ROWS:]):
        level = row.get("level", "-")
        rows.append(
            html.Div(
                style={
                    "display": "grid",
                    "gridTemplateColumns": "185px 72px 1fr",
                    "gap": "12px",
                    "padding": "7px 0",
                    "borderBottom": f"1px solid {GRID_COLOR}",
                    "fontFamily": "SFMono-Regular, Consolas, monospace",
                    "fontSize": "12px",
                },
                children=[
                    html.Div(str(row.get("ts", "-"))[:23], style={"color": TEXT_MUTED}),
                    html.Div(level, style={"color": status_color(level)}),
                    html.Div(
                        str(row.get("message", "")),
                        style={"color": TEXT_MAIN, "overflowWrap": "anywhere"},
                    ),
                ],
            )
        )
    return rows


def mtm_color(position, entry_price, mark_price):
    try:
        position = float(position)
        entry_price = float(entry_price)
        mark_price = float(mark_price)
    except Exception:
        return TEXT_MAIN

    if position > 0:
        return POSITIVE if mark_price > entry_price else NEGATIVE if mark_price < entry_price else TEXT_MAIN
    if position < 0:
        return POSITIVE if mark_price < entry_price else NEGATIVE if mark_price > entry_price else TEXT_MAIN
    return TEXT_MAIN


def format_table_number(value):
    if value == "-":
        return value
    try:
        return f"{float(value):,.2f}"
    except Exception:
        return value


def format_position(value):
    if value == "-":
        return value
    try:
        return f"{float(value):,.4f}"
    except Exception:
        return value


def format_analytics_value(value):
    if isinstance(value, float):
        return f"{value:,.4f}"
    if isinstance(value, (int, bool)):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def format_order_id(value):
    if value == "-":
        return value
    value = str(value)
    return f"{value[:6]}...{value[-6:]}" if len(value) > 14 else value


def side_color(value):
    if value == "BUY":
        return POSITIVE
    if value == "SELL":
        return NEGATIVE
    return TEXT_MAIN


def status_color(value):
    if value in ["FILLED", "PARTIALLY_FILLED"]:
        return POSITIVE
    if value in ["INFO"]:
        return EQUITY_ACCENT
    if value in ["WARNING", "WARN"]:
        return "#FBBF24"
    if value in ["ERROR", "CRITICAL", "CANCELED", "FAILED", "EXPIRED", "REJECTED"]:
        return NEGATIVE
    return TEXT_MAIN


# ── Risk & Exposure + Quoting panels (their own callback) ─────────────────────

LIMIT_LABELS = {
    "gross_leverage": "Gross Leverage",
    "gross_notional": "Gross Notional",
    "net_notional": "Net Notional",
    "max_drawdown_pct": "Max Drawdown",
    "daily_loss": "Daily Loss",
}


@app.callback(
    [
        Output("risk-metrics", "children"),
        Output("risk-limit-gauges", "children"),
        Output("risk-breach-banner", "children"),
        Output("risk-breach-banner", "style"),
        Output("risk-as-of", "children"),
        Output("quoting-detail", "children"),
        Output("inventory-rows", "children"),
        Output("markout-row", "children"),
        Output("liquidation-row", "children"),
        Output("latency-row", "children"),
    ],
    Input("interval-trigger", "n_intervals"),
)
def update_risk_panels(_):
    state = load_state()
    risk = state.get("risk", {}) or {}
    analytics = state.get("analytics", {}) or {}
    symbol_analytics = state.get("symbol_analytics", {}) or {}
    latency = state.get("latency", {}) or {}
    markout = state.get("markout", {}) or {}
    liquidation = state.get("liquidation", {}) or {}
    summary = state.get("summary", {}) or {}

    banner_children, banner_style = build_breach_banner(risk)
    as_of = (
        f"{int(risk.get('n_return_obs', 0))} return obs · "
        f"{int(risk.get('var_confidence', 0.95) * 100)}% VaR"
    )
    return (
        build_risk_metric_cards(risk),
        build_limit_gauges(risk),
        banner_children,
        banner_style,
        as_of,
        build_quoting_detail(symbol_analytics, analytics),
        build_inventory_rows(risk),
        build_markout_row(markout),
        build_liquidation_row(liquidation),
        build_latency_row(latency, summary),
    )


def build_liquidation_row(liquidation: dict):
    by_symbol = (liquidation or {}).get("by_symbol", {})
    if not by_symbol:
        return html.Div("Flat — no inventory to clear.",
                        style={"color": POSITIVE, "fontSize": "13px"})
    total = float((liquidation or {}).get("total_cost", 0.0))
    tiles = [_risk_tile("Cost to Go Flat", format_money(total),
                        NEGATIVE if total > 0 else TEXT_MAIN)]
    for symbol in sorted(by_symbol):
        cell = by_symbol[symbol]
        label = symbol + ("" if cell.get("fully_fillable", True) else " ⚠thin")
        tiles.append(_risk_tile(
            label,
            f"{cell.get('impact_bps', 0.0):.2f} bps · {format_money(cell.get('total_cost', 0.0))}",
            NEGATIVE if cell.get("total_cost", 0.0) > 0 else TEXT_MAIN))
    return html.Div(tiles, style={"display": "flex", "flexWrap": "wrap"})


def build_markout_row(markout: dict):
    by_horizon = (markout or {}).get("by_horizon", {})
    fills = int((markout or {}).get("fills_recorded", 0))
    if not by_horizon:
        return html.Div("No fills scored yet",
                        style={"color": TEXT_MUTED, "fontSize": "13px"})
    tiles = []
    for label in (markout.get("horizons") or sorted(by_horizon)):
        cell = by_horizon.get(label, {})
        mean = float(cell.get("mean_bps", 0.0))
        # Positive markout = favourable fill; negative = adverse selection.
        color = POSITIVE if mean >= 0 else NEGATIVE
        tiles.append(_risk_tile(f"Markout {label}",
                                f"{mean:+.3f} bps  (n={int(cell.get('count', 0))})", color))
    tiles.append(_risk_tile("Fills Scored", f"{fills:,}"))
    return html.Div(tiles, style={"display": "flex", "flexWrap": "wrap"})


def build_latency_row(latency: dict, summary: dict | None = None):
    summary = summary or {}
    feed_age = summary.get("feed_age_seconds", 0.0)
    feed_stale = bool(summary.get("feed_stale", False))
    feed_color = NEGATIVE if feed_stale else POSITIVE
    if not latency or not latency.get("stages"):
        # Even before latency samples land, the feed-health tile is useful.
        return html.Div([_risk_tile("Feed Age", f"{feed_age:,.1f} s", feed_color)],
                        style={"display": "flex", "flexWrap": "wrap"})
    decision = latency.get("stages", {}).get("tick_to_decision", {})
    quote = latency.get("stages", {}).get("quote_submit", {})
    tiles = [
        _risk_tile("Tick→Decision p50", f"{decision.get('p50_us', 0.0):,.1f} µs"),
        _risk_tile("Tick→Decision p99", f"{decision.get('p99_us', 0.0):,.1f} µs"),
        _risk_tile("Quote Speed p50", f"{quote.get('p50_us', 0.0):,.1f} µs"),
        _risk_tile("Quote Speed p99", f"{quote.get('p99_us', 0.0):,.1f} µs"),
        _risk_tile("Quotes Sent", f"{int(quote.get('count', 0)):,}"),
        _risk_tile("Throughput", f"{latency.get('throughput_per_s', 0.0):,.0f} tk/s"),
        _risk_tile("Ticks Processed", f"{int(latency.get('events', 0)):,}"),
        _risk_tile("Feed Age", f"{feed_age:,.1f} s" + ("  STALE" if feed_stale else ""),
                   feed_color),
    ]
    return html.Div(tiles, style={"display": "flex", "flexWrap": "wrap"})


def _risk_tile(label, value_str, color=TEXT_MAIN):
    return html.Div(
        style={
            "flex": "1", "minWidth": "135px", "backgroundColor": HEADER_COLOR,
            "borderRadius": "8px", "padding": "10px 12px", "margin": "4px",
        },
        children=[
            html.Div(label, style={
                "color": TEXT_MUTED, "fontSize": "10px",
                "textTransform": "uppercase", "letterSpacing": "0.04em",
            }),
            html.Div(value_str, style={
                "color": color, "fontSize": "18px", "fontWeight": "700", "marginTop": "4px",
            }),
        ],
    )


def _kv_row(key, value, value_color=TEXT_MAIN):
    return html.Div(
        style={
            "display": "flex", "justifyContent": "space-between", "gap": "14px",
            "padding": "7px 0", "borderBottom": f"1px solid {GRID_COLOR}",
        },
        children=[
            html.Div(str(key), style={
                "color": TEXT_MUTED, "fontSize": "12px", "textTransform": "uppercase",
            }),
            html.Div(str(value), style={
                "color": value_color, "fontSize": "14px", "fontWeight": "700",
                "textAlign": "right", "overflowWrap": "anywhere",
            }),
        ],
    )


def build_risk_metric_cards(risk: dict):
    if not risk:
        return html.Div("No risk data yet",
                        style={"color": TEXT_MUTED, "fontSize": "14px"})
    g = risk.get
    loss_color = lambda v: NEGATIVE if v else TEXT_MAIN
    tiles = [
        _risk_tile("Sharpe (ann.)", f"{g('sharpe', 0.0):.2f}", signal_color(g('sharpe', 0.0))),
        _risk_tile("Sortino (ann.)", f"{g('sortino', 0.0):.2f}", signal_color(g('sortino', 0.0))),
        _risk_tile("Realized Vol (ann.)", format_pct(g('realized_vol', 0.0))),
        _risk_tile("Hit Rate", format_pct(g('hit_rate', 0.0))),
        _risk_tile("Session PnL", format_money(g('session_pnl', 0.0)), signal_color(g('session_pnl', 0.0))),
        _risk_tile("VaR 95%", format_money(g('var_95', 0.0)), loss_color(g('var_95', 0.0))),
        _risk_tile("CVaR 95%", format_money(g('cvar_95', 0.0)), loss_color(g('cvar_95', 0.0))),
        _risk_tile("Gross Notional", format_money(g('gross_notional', 0.0))),
        _risk_tile("Net Notional", format_money(g('net_notional', 0.0)), signal_color(g('net_notional', 0.0))),
        _risk_tile("Gross Leverage", f"{g('gross_leverage', 0.0):.2f}x"),
        _risk_tile("Net Leverage", f"{g('net_leverage', 0.0):+.2f}x", signal_color(g('net_leverage', 0.0))),
        _risk_tile("Turnover", format_money(g('turnover', 0.0))),
        _risk_tile("Fees Paid", format_money(g('total_fees', 0.0)),
                   NEGATIVE if g('total_fees', 0.0) else TEXT_MAIN),
        _risk_tile("# Trades", str(int(g('n_trades', 0)))),
        _risk_tile("Largest Position", format_money(g('largest_position_notional', 0.0))),
        _risk_tile("Open Positions", str(int(g('open_positions', 0)))),
    ]
    return html.Div(tiles, style={"display": "flex", "flexWrap": "wrap"})


def build_limit_gauges(risk: dict):
    util = (risk or {}).get("limit_utilization", {})
    if not util:
        return html.Div("No risk limits configured",
                        style={"color": TEXT_MUTED, "fontSize": "13px"})
    rows = []
    for key, frac in util.items():
        try:
            frac = float(frac)
        except Exception:
            continue
        width_pct = max(0.0, min(frac, 1.0)) * 100.0
        color = POSITIVE if frac < 0.7 else ("#FBBF24" if frac < 1.0 else NEGATIVE)
        rows.append(html.Div(
            style={"margin": "8px 0"},
            children=[
                html.Div(
                    style={"display": "flex", "justifyContent": "space-between", "fontSize": "12px"},
                    children=[
                        html.Span(LIMIT_LABELS.get(key, key), style={"color": TEXT_MUTED}),
                        html.Span(f"{frac * 100:.0f}%", style={"color": color, "fontWeight": "700"}),
                    ],
                ),
                html.Div(
                    style={"backgroundColor": HEADER_COLOR, "borderRadius": "4px",
                           "height": "8px", "marginTop": "3px", "overflow": "hidden"},
                    children=[html.Div(style={"width": f"{width_pct}%",
                                              "backgroundColor": color, "height": "8px"})],
                ),
            ],
        ))
    return rows


def build_breach_banner(risk: dict):
    breaches = (risk or {}).get("breaches", [])
    if not breaches:
        return "", {"display": "none"}
    worst = (risk or {}).get("worst_severity", "warning")
    is_critical = worst == "critical"
    bg = NEGATIVE if is_critical else "#FBBF24"
    items = "  |  ".join(
        f"{b.get('name')}={float(b.get('value', 0)):.4g} > {float(b.get('limit', 0)):.4g}"
        for b in breaches
    )
    prefix = "RISK HALT — TRADING SUSPENDED — " if is_critical else "RISK WARNING — "
    style = {
        "display": "block", "backgroundColor": bg, "color": "#0B0F19",
        "fontWeight": "800", "padding": "10px 14px", "borderRadius": "8px",
        "marginBottom": "12px", "fontSize": "14px",
        "animation": "flash 1s infinite" if is_critical else "none",
    }
    return prefix + items, style


def build_quoting_detail(symbol_analytics: dict, analytics: dict):
    # Prefer the per-symbol view (every instrument at once); fall back to the
    # flat single-symbol detail for non-quoting strategies.
    quoting = {s: a for s, a in (symbol_analytics or {}).items()
               if isinstance(a, dict) and "reservation_price" in a}
    if quoting:
        return _quoting_table(quoting)
    if analytics and "reservation_price" in analytics:
        return _quoting_table({analytics.get("symbol", "-"): analytics})
    return html.Div(
        "Active strategy is not quoting (run the inventory_market_maker to populate this panel).",
        style={"color": TEXT_MUTED, "fontSize": "13px"},
    )


def _quoting_table(quoting: dict):
    """One row per symbol: fair value, reservation, live bid/ask, spread, skew, inventory."""
    columns = "1.0fr 1.1fr 1.1fr 1.2fr 1.2fr 0.9fr 0.9fr 0.9fr 0.8fr"
    header = html.Div(
        style={"display": "grid", "gridTemplateColumns": columns, "gap": "6px",
               "padding": "6px 0", "borderBottom": f"1px solid {GRID_COLOR}",
               "fontSize": "10px", "color": TEXT_MUTED, "textTransform": "uppercase"},
        children=[html.Div("Symbol"), html.Div("Fair", style={"textAlign": "right"}),
                  html.Div("Reserv.", style={"textAlign": "right"}),
                  html.Div("Bid ×sz", style={"textAlign": "right"}),
                  html.Div("Ask ×sz", style={"textAlign": "right"}),
                  html.Div("½Spd bps", style={"textAlign": "right"}),
                  html.Div("Skew bps", style={"textAlign": "right"}),
                  html.Div("Inv", style={"textAlign": "right"}),
                  html.Div("Uptime", style={"textAlign": "right"})],
    )
    rows = [header]
    for symbol in sorted(quoting):
        a = quoting[symbol].get
        skew = a("skew_bps", 0.0)
        inv = a("inventory", 0.0)
        cell = {"textAlign": "right", "fontSize": "12px"}
        rows.append(html.Div(
            style={"display": "grid", "gridTemplateColumns": columns, "gap": "6px",
                   "padding": "7px 0", "borderBottom": f"1px solid {GRID_COLOR}"},
            children=[
                html.Div(symbol, style={"color": TEXT_MAIN, "fontWeight": "700", "fontSize": "12px"}),
                html.Div(format_table_number(a("fair_value", 0.0)), style=cell),
                html.Div(format_table_number(a("reservation_price", 0.0)), style=cell),
                html.Div(f"{format_table_number(a('quote_bid', 0.0))} ×{format_position(a('quote_bid_size', 0.0))}",
                         style={**cell, "color": POSITIVE}),
                html.Div(f"{format_table_number(a('quote_ask', 0.0))} ×{format_position(a('quote_ask_size', 0.0))}",
                         style={**cell, "color": NEGATIVE}),
                html.Div(f"{a('half_spread_bps', 0.0):.2f}", style=cell),
                html.Div(f"{skew:+.2f}", style={**cell, "color": signal_color(-skew)}),
                html.Div(format_position(inv), style={**cell, "color": signal_color(inv)}),
                html.Div(f"{a('quote_uptime_pct', 0.0) * 100:.0f}%", style=cell),
            ],
        ))
    return html.Div(rows)


def build_inventory_rows(risk: dict):
    inventory = (risk or {}).get("inventory", {})
    notionals = (risk or {}).get("position_notional", {})
    if not inventory:
        return html.Div("No open inventory",
                        style={"color": TEXT_MUTED, "fontSize": "13px"})
    rows = [
        html.Div(
            style={"display": "grid", "gridTemplateColumns": "1fr 1fr 1fr",
                   "padding": "6px 0", "borderBottom": f"1px solid {GRID_COLOR}",
                   "fontSize": "11px", "color": TEXT_MUTED, "textTransform": "uppercase"},
            children=[html.Div("Symbol"),
                      html.Div("Position", style={"textAlign": "right"}),
                      html.Div("Notional", style={"textAlign": "right"})],
        )
    ]
    for symbol in sorted(inventory):
        position = inventory[symbol]
        notional = notionals.get(symbol, 0.0)
        rows.append(html.Div(
            style={"display": "grid", "gridTemplateColumns": "1fr 1fr 1fr",
                   "padding": "7px 0", "borderBottom": f"1px solid {GRID_COLOR}",
                   "fontSize": "13px"},
            children=[
                html.Div(symbol, style={"color": TEXT_MAIN, "fontWeight": "700"}),
                html.Div(format_position(position),
                         style={"color": signal_color(position), "fontWeight": "700",
                                "textAlign": "right"}),
                html.Div(format_money(notional),
                         style={"color": signal_color(notional), "textAlign": "right"}),
            ],
        ))
    return rows


if __name__ == "__main__":
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    app.run(debug=False, host="0.0.0.0", port=int(os.getenv("PORT", "8052")))
