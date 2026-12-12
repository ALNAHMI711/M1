CREATE TABLE IF NOT EXISTS testnet_fills (
 symbol TEXT NOT NULL,
 trade_id INTEGER NOT NULL,
 client_order_id TEXT NOT NULL,
 side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
 quantity TEXT NOT NULL,
 price TEXT NOT NULL,
 commission TEXT NOT NULL,
 commission_asset TEXT NOT NULL,
 commission_quote TEXT NOT NULL,
 trade_time INTEGER NOT NULL,
 PRIMARY KEY(symbol, trade_id)
);
CREATE TABLE IF NOT EXISTS testnet_risk_ledger (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 client_order_id TEXT NOT NULL,
 allowed INTEGER NOT NULL,
 reasons TEXT NOT NULL,
 metrics_json TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS testnet_daily_loss_latch (
 day TEXT PRIMARY KEY,
 loss_pct TEXT NOT NULL,
 created_at TEXT NOT NULL
);
