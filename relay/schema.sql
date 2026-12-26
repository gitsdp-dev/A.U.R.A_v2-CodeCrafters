-- A.U.R.A v2 Room Watch Telegram Relay — D1 Schema
-- Photos and plaintext secrets are NEVER stored in this database.

CREATE TABLE IF NOT EXISTS devices (
  device_id TEXT PRIMARY KEY,
  secret_hash TEXT NOT NULL,
  chat_id TEXT,
  telegram_username TEXT,
  paired_at INTEGER,
  last_alert_at INTEGER,
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_devices_chat_id
  ON devices (chat_id)
  WHERE chat_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS pairing_codes (
  code_hash TEXT PRIMARY KEY,
  device_id TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  used_at INTEGER,
  created_at INTEGER NOT NULL,
  FOREIGN KEY (device_id) REFERENCES devices (device_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pairing_codes_device_id
  ON pairing_codes (device_id);

CREATE INDEX IF NOT EXISTS idx_pairing_codes_expires_at
  ON pairing_codes (expires_at);

CREATE TABLE IF NOT EXISTS alerts (
  alert_id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  message_id INTEGER,
  label TEXT NOT NULL,
  status TEXT NOT NULL, -- pending | lock_requested | locked | lock_failed | dismissed | expired
  action TEXT,          -- lock | dismiss
  error_text TEXT,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  acted_at INTEGER,
  acked_at INTEGER,
  FOREIGN KEY (device_id) REFERENCES devices (device_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_alerts_device_status
  ON alerts (device_id, status, expires_at);

CREATE INDEX IF NOT EXISTS idx_alerts_expires_at
  ON alerts (expires_at);

CREATE TABLE IF NOT EXISTS rate_limits (
  bucket_key TEXT PRIMARY KEY,
  count INTEGER NOT NULL,
  window_end INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rate_limits_window_end
  ON rate_limits (window_end);
