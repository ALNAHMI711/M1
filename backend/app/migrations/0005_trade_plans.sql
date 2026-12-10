CREATE TABLE IF NOT EXISTS trade_plans (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 mode TEXT NOT NULL CHECK(mode IN ('PAPER','TESTNET')),
 owner TEXT NOT NULL,
 symbol TEXT NOT NULL,
 entry TEXT NOT NULL,
 initial_quantity TEXT NOT NULL,
 stop TEXT NOT NULL,
 targets_json TEXT NOT NULL,
 breakeven_after INTEGER,
 trailing_percent TEXT,
 trailing_after INTEGER NOT NULL DEFAULT 0,
 highest TEXT NOT NULL,
 reached INTEGER NOT NULL DEFAULT 0,
 stopped INTEGER NOT NULL DEFAULT 0,
 exit_sequence INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(status IN ('ACTIVE','CLOSED','CANCELLED')),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
-- Testnet is one shared exchange account; PAPER accounts are per user.
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_paper_plan ON trade_plans(owner,symbol) WHERE status='ACTIVE' AND mode='PAPER';
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_testnet_plan ON trade_plans(symbol) WHERE status='ACTIVE' AND mode='TESTNET';
