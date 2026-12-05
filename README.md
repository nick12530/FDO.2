# NIFTY Institutional SMC Trading Terminal & MT5 Bridge

An algorithmic Smart Money Concepts (SMC) workstation for **Gold (XAUUSD)** and major Forex pairs (**EURUSD** and **GBPUSD**). The official TradingView embed displays the chart and native technical studies; signal analysis and order execution use current, verified MetaTrader 5 (MT5) broker data.

---

## 🌟 Key Features

### 1. 📊 Broker-Verified Signal Engine
- **MT5-Only Signal Inputs**: Quotes, candles, and symbol specifications come directly from the connected local MT5 bridge. Without fresh broker data, the dashboard waits and does not create synthetic prices or signals.
- **Technical Confluence**: Order Blocks, Fair Value Gaps, BOS/CHoCH structure, and related indicators are calculated from verified broker candles.
- **SMC Indicator Overlay (ON / OFF)**: Toggle all SMC technical layers directly over the chart with a single click. When OFF, inspect naked candlestick price action; when ON, analyze institutional POIs, mitigation status, and Dealing Range equilibrium.
- **Granular Layer Controls**: Selectively enable or disable Order Blocks, Fair Value Gaps, Structure Breaks, Signal Targets, and Live Active Broker Trades.

### 2. ⚡ Direct MetaTrader 5 (MT5) Bridge & Broker Synchronization
- **Bidirectional Live Execution**: Trades executed in the terminal reflect instantaneously on your connected MT5 terminal (demo or live accounts).
- **PC-Local Broker Telemetry**: Balance, equity, margin level, and floating P&L synchronize through a high-speed Python bridge bound to `http://127.0.0.1:8000`.
- **Strategy Rationale Logging**: Every order sent to MT5 attaches institutional order block rationales and client tracking tags directly into MT5 order comments.
- **One-Click Break-Even Lock**: Lock profit on any running trade by shifting the stop loss to Entry + spread directly from the terminal.

### 3. 🌐 News & Macro Catalyst Feed
- **RSS Headline Relay**: The dashboard relays MarketWatch Top Stories and real-time RSS feeds with 60-second caching. Headlines without a valid publication time, older than 24 hours, or more than five minutes in the future are excluded; RSS availability and timestamps may still be delayed.
- **Deterministic Dictionary Sentiment**: Headline keywords are scored locally for catalyst context. This is a heuristic filter, not an event forecast or a measured market-response model.
- **Direct Article Navigation**: Inspect source links directly from the news feed to read complete verified financial publications in your browser.

### 4. 🛡️ Risk Controls & Broker Preflight
- **Risk-Budget Sizing**: Volume is rounded down to the broker step using the executable bid/ask and verified broker tick economics. Missing symbol specifications block sizing; stop-price estimates exclude costs that are not supplied by the broker.
- **Portfolio Stop-Risk Cap**: The MT5 bridge sums estimated downside at current stops across open positions and pending broker orders, then limits new exposure to the configured portfolio cap (6% of equity in the current configuration).
- **Fail-Closed Exposure Checks**: Missing stops or symbol risk specifications make total exposure unknown and block new orders.
- **Pre-Order Validation**: The bridge revalidates executable quotes and spread before each send attempt, recalculates risk, and uses MT5 `order_check`. Missing, crossed, or over-limit quotes block the order.
- **Daily Loss Circuit Breaker & Kill Switch**: Independent controls block new trading when configured loss limits are reached and provide an emergency close action.
- **Single Risk Configuration**: `risk-config.json` is validated by both the dashboard and local bridge. The current settings are 2% per trade, 6% maximum portfolio stop-risk, 4% daily loss, and five open positions; no values are changed by startup.

### 5. 🔊 Distinct Procedural Audio Synthesizer
- Procedural Web Audio API sound generator with zero external audio assets:
  - **Signals**: Soft harmonic crystal bell (Buy: uplifting E5→B5 chime; Sell: grounding D5→A4 chime).
  - **Precision Entries**: Separate three-note alert for strict, near-entry A+ setups.
  - **Trade Execution**: Mechanical order fill click + rising confirmation blip.
  - **Profits**: Triumphant ascending 4-note major arpeggio (C5 → E5 → G5 → C6).
  - **Losses**: Subdued descending warning tone (D4 → A3).

### 6. 📈 Signal Quality & System Health
- **Feed Diagnostics**: The dashboard shows broker quote/candle freshness and scanner readiness/rejection reasons.
- **Versioned Signal Scores**: Signal scores use a consistent 0–100 confluence scale (policy v3), not a win-probability estimate. The scanner compresses only its upper score tail, retains the raw component total, and preserves negative macro contributions.
- **Closed-Trade Statistics**: Win rate, broker-reported net P&L, profit factor, and average outcome are calculated from observed closed MT5 deal history.
- **Prospective Signal Validation**: A local journal logs READY signal triggers using closed broker M1 candles that begin no earlier than the signal's availability time.
- **Stable Signal Audit**: Baseline V1 setup IDs are derived from symbol, strategy, timeframe, direction, and source candle. Lifecycle transitions are deduplicated and retained with scoring-policy and setup-class provenance; broker-confirmed open positions are reconciled into the local trade journal.
- **Compact Account Scanner**: Broker balance, equity, and free margin remain visible on narrow screens; scanner cards start compact and expand on demand.
- **Volume Source Clarity**: Volume and candle-direction delta are broker tick-volume proxies; they do not identify institutional participants or exchange-side buy/sell flow.

### Read-only historical research
- The local bridge exposes `GET /api/research/candles` and `GET /api/research/ticks`. Both require an attached MT5 account and return MT5-sourced records with symbol/account provenance; neither endpoint can place or modify an order.
- Candle responses contain only fully closed bars and are capped at 150,000 records. The UI requests seven-day tick history in six-hour chunks, each subject to the 500,000-record bridge limit; small results are cached briefly per MT5 account and range. Unavailable tick history is reported, never replaced with generated quotes.
- `src/engine/historicalReplay.ts` discovers existing technical strategy signals using only candles available at each close and evaluates entries/exits on executable historical bid/ask ticks. Trades spanning tick gaps over 60 seconds remain unresolved. It reports gross R outcomes separately; net expectancy, net profit factor, and net drawdown remain unavailable unless an explicit transaction-cost schedule is supplied.
- The **Strategy Performance** tab loads the most recent seven days explicitly on request, verifies all responses belong to the same MT5 account and broker symbol, and hides gross summary figures until resolved-sample and out-of-sample minimums are met.
- Historical economic-calendar and headline sentiment archives are not exposed by the bridge. SMC replay requiring those inputs and live-vs-historical policy comparisons must therefore be reported as unavailable. No historical performance figures are synthesized.

---

## 🏗️ Architecture & Tech Stack

- **Frontend**: React 19, TypeScript, Vite, Tailwind CSS v4, Lucide Icons.
- **State Architecture**: Fine-grained subscription channels via `useSyncExternalStore` for microsecond render stability.
- **Charting**: Official TradingView Advanced Chart embed with configurable native EMA, RSI, and MACD studies.
- **Market Data**: TradingView supplies the displayed chart; the local MT5 bridge supplies signal calculations and execution quotes. Custom SMC drawings are not injected into the TradingView embed.
- **Audio Engine**: Native procedural Web Audio API with oscillators, biquad lowpass filters, and exponential gain ramping.
- **Broker Bridge**: Python 3 `MetaTrader5` socket bridge / REST bridge compatible with standard MT5 Windows installations.

---

## 🚀 Quick Start Guide

### Prerequisites
- Node.js 22+ and npm
- Python and MetaTrader 5 installed on the same Windows PC (for live broker execution)

### 1. Install & Run on the PC
```bash
# Clone the repository
git clone https://github.com/nick12530/FDO.git
cd FDO

# Install dependencies
npm install

# Start the PC-only bridge and dashboard
powershell -ExecutionPolicy Bypass -File .\mt5-bridge\start_pc.ps1
```

### 2. Connect MetaTrader 5
1. Open MT5 Desktop and sign in to your demo or live account.
2. Start the local bridge server via `start_pc.ps1` or `python mt5-bridge/server.py`.
3. In the terminal header, click **MT5 Bridge** to verify connectivity.
4. Confirm live quotes and telemetry appear in the terminal.
