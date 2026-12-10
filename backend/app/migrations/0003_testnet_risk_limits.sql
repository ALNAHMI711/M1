-- Deliberately no seed row: trading stays refused until an admin sets limits.
CREATE TABLE IF NOT EXISTS testnet_risk_limits (
 id INTEGER PRIMARY KEY CHECK(id=1),
 limits_json TEXT NOT NULL,
 updated_by TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
