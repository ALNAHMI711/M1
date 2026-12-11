CREATE TABLE IF NOT EXISTS ai_providers (
 name TEXT PRIMARY KEY,
 kind TEXT NOT NULL CHECK(kind IN ('openai_compatible','anthropic')),
 base_url TEXT NOT NULL,
 model TEXT NOT NULL,
 key_ciphertext BLOB NOT NULL,
 key_nonce BLOB NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1,
 last_test_ok INTEGER,
 updated_by TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_channel (
 id INTEGER PRIMARY KEY CHECK(id=1),
 chat_id TEXT NOT NULL,
 token_ciphertext BLOB NOT NULL,
 token_nonce BLOB NOT NULL,
 cursor INTEGER NOT NULL,
 updated_by TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
