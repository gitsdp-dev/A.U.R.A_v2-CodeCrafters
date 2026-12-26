/**
 * A.U.R.A v2 Room Watch Telegram Relay (Cloudflare Worker + D1, free plan).
 *
 * Security invariants:
 * - BOT_TOKEN and WEBHOOK_SECRET live only in Wrangler secrets (never logged).
 * - Device secrets and pairing codes are stored only as SHA-256 hex hashes.
 * - Photos are forwarded directly to Telegram sendPhoto in memory; never stored.
 * - Webhook requests must pass constant-time X-Telegram-Bot-Api-Secret-Token verification.
 * - Button taps are accepted only from the currently paired chat, once, within TTL.
 * - "PC locked" is sent only after A.U.R.A confirms via POST /ack.
 */

const BASE64URL_ALPHABET =
  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
const TEXT_ENCODER = new TextEncoder();
const MAX_JSON_BODY_BYTES = 16_384;
const TELEGRAM_API_BASE = "https://api.telegram.org";

/**
 * Parse a positive integer env var with a safe default.
 * @param {unknown} raw
 * @param {number} fallback
 * @returns {number}
 */
function envInt(raw, fallback) {
  const parsed = Number.parseInt(String(raw ?? ""), 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

/** @returns {number} Current Unix timestamp in seconds. */
function nowSec() {
  return Math.floor(Date.now() / 1000);
}

/**
 * Structured JSON log (never pass secrets, headers, or photo bytes).
 * @param {"log"|"error"} level
 * @param {Record<string, unknown>} payload
 */
function logJson(level, payload) {
  const line = JSON.stringify(payload);
  if (level === "error") {
    console.error(line);
  } else {
    console.log(line);
  }
}

/**
 * @param {unknown} body
 * @param {number} [status]
 * @returns {Response}
 */
function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/**
 * Generate cryptographically random base64url string.
 * @param {number} byteLen
 * @returns {string}
 */
function randomToken(byteLen) {
  const bytes = new Uint8Array(byteLen);
  crypto.getRandomValues(bytes);
  let out = "";
  for (let i = 0; i < bytes.length; i += 1) {
    out += BASE64URL_ALPHABET[bytes[i] & 63];
  }
  return out;
}

/**
 * Generate a human-safe pairing code allowed in Telegram deep links
 * (`[A-Za-z0-9_-]{1,64}`).
 * @returns {string}
 */
function randomPairCode() {
  // 20 chars from 64-symbol alphabet => 120 bits of entropy.
  return randomToken(20);
}

/**
 * @param {string} value
 * @returns {Promise<string>} Lowercase SHA-256 hex digest.
 */
async function sha256Hex(value) {
  const digest = await crypto.subtle.digest("SHA-256", TEXT_ENCODER.encode(value));
  const bytes = new Uint8Array(digest);
  let hex = "";
  for (let i = 0; i < bytes.length; i += 1) {
    hex += bytes[i].toString(16).padStart(2, "0");
  }
  return hex;
}

/**
 * Constant-time string comparison using fixed-size SHA-256 digests so
 * secret lengths are never leaked via timing.
 * @param {string} provided
 * @param {string} expected
 * @returns {Promise<boolean>}
 */
async function timingSafeStringEqual(provided, expected) {
  if (typeof provided !== "string" || typeof expected !== "string") {
    return false;
  }
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", TEXT_ENCODER.encode(provided)),
    crypto.subtle.digest("SHA-256", TEXT_ENCODER.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(a, b);
}

/**
 * Detect D1/Workers quota or throttling errors.
 * @param {unknown} err
 * @returns {boolean}
 */
function isQuotaError(err) {
  const msg = String(err instanceof Error ? err.message : err).toLowerCase();
  return (
    msg.includes("quota") ||
    msg.includes("limit exceeded") ||
    msg.includes("too many requests") ||
    msg.includes("rows written") ||
    msg.includes("rows read") ||
    msg.includes("storage limit") ||
    msg.includes("rate limit")
  );
}

/**
 * Enforce a fixed-window counter in D1. Returns whether the request is allowed.
 * @param {any} db
 * @param {string} bucketKey
 * @param {number} limit
 * @param {number} windowSeconds
 * @param {number} now
 * @returns {Promise<{allowed: boolean, retryAfter: number}>}
 */
async function checkRateLimit(db, bucketKey, limit, windowSeconds, now) {
  const windowEnd = now + windowSeconds;
  // Opportunistic bounded cleanup of stale windows (keeps D1 tiny).
  await db
    .prepare("DELETE FROM rate_limits WHERE window_end <= ? AND bucket_key != ?")
    .bind(now, bucketKey)
    .run();

  const existing = await db
    .prepare("SELECT count, window_end FROM rate_limits WHERE bucket_key = ?")
    .bind(bucketKey)
    .first();

  if (!existing || Number(existing.window_end) <= now) {
    await db
      .prepare(
        "INSERT OR REPLACE INTO rate_limits (bucket_key, count, window_end) VALUES (?, 1, ?)"
      )
      .bind(bucketKey, windowEnd)
      .run();
    return { allowed: true, retryAfter: 0 };
  }

  const currentCount = Number(existing.count);
  const currentEnd = Number(existing.window_end);
  if (currentCount >= limit) {
    return { allowed: false, retryAfter: Math.max(1, currentEnd - now) };
  }

  const upd = await db
    .prepare(
      "UPDATE rate_limits SET count = count + 1 WHERE bucket_key = ? AND window_end = ? AND count < ?"
    )
    .bind(bucketKey, currentEnd, limit)
    .run();
  if (!upd?.meta?.changes) {
    return { allowed: false, retryAfter: Math.max(1, currentEnd - now) };
  }
  return { allowed: true, retryAfter: 0 };
}

/**
 * Parse a bounded JSON request body.
 * @param {Request} request
 * @returns {Promise<any | null>}
 */
async function readBoundedJson(request) {
  const contentLength = Number.parseInt(
    request.headers.get("Content-Length") || "0",
    10
  );
  if (Number.isFinite(contentLength) && contentLength > MAX_JSON_BODY_BYTES) {
    throw new HttpError(413, "Request body too large.");
  }
  const raw = await request.text();
  if (raw.length > MAX_JSON_BODY_BYTES) {
    throw new HttpError(413, "Request body too large.");
  }
  if (!raw.trim()) {
    return {};
  }
  try {
    return JSON.parse(raw);
  } catch {
    throw new HttpError(400, "Invalid JSON body.");
  }
}

class HttpError extends Error {
  /**
   * @param {number} status
   * @param {string} message
   * @param {number} [retryAfter]
   */
  constructor(status, message, retryAfter = 0) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

/**
 * Authenticate a device using `X-Device-Id` and `X-Device-Secret`.
 * Returns the device row (never includes raw secret).
 * @param {Request} request
 * @param {any} db
 */
async function authenticateDevice(request, db) {
  const deviceId = (request.headers.get("X-Device-Id") || "").trim();
  const deviceSecret = (request.headers.get("X-Device-Secret") || "").trim();
  if (!deviceId || !deviceSecret || deviceId.length > 128 || deviceSecret.length > 256) {
    throw new HttpError(401, "Missing or invalid device credentials.");
  }
  const row = await db
    .prepare(
      "SELECT device_id, secret_hash, chat_id, telegram_username, paired_at, last_alert_at FROM devices WHERE device_id = ?"
    )
    .bind(deviceId)
    .first();
  if (!row) {
    // Still spend equivalent hashing work to avoid trivial user enumeration timing.
    await sha256Hex(deviceSecret);
    throw new HttpError(401, "Invalid device credentials.");
  }
  const providedHash = await sha256Hex(deviceSecret);
  const ok = await timingSafeStringEqual(providedHash, String(row.secret_hash));
  if (!ok) {
    throw new HttpError(401, "Invalid device credentials.");
  }
  return row;
}

/**
 * Call a Telegram Bot API JSON endpoint. Never logs botToken or request URL.
 * @param {any} env
 * @param {string} method
 * @param {Record<string, unknown>} payload
 * @returns {Promise<{ok: boolean, result?: any, status: number, description?: string, retryAfter?: number}>}
 */
async function telegramJson(env, method, payload) {
  const token = String(env.BOT_TOKEN || "").trim();
  if (!token) {
    return { ok: false, status: 503, description: "Relay bot token not configured." };
  }
  const url = `${TELEGRAM_API_BASE}/bot${token}/${method}`;
  let resp;
  try {
    resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (err) {
    logJson("error", {
      event: "telegram_fetch_failed",
      method,
      error: err instanceof Error ? err.name : "network_error",
    });
    return { ok: false, status: 502, description: "Telegram unreachable." };
  }

  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  if (!resp.ok || !data || data.ok !== true) {
    const retryAfter = Number(data?.parameters?.retry_after || 0);
    const description = String(data?.description || `HTTP ${resp.status}`).slice(0, 160);
    logJson("error", {
      event: "telegram_api_error",
      method,
      status: resp.status,
      retry_after: retryAfter || undefined,
    });
    return { ok: false, status: resp.status, description, retryAfter };
  }
  return { ok: true, result: data.result, status: resp.status };
}

/**
 * Forward an in-memory JPEG Blob to Telegram sendPhoto without persisting it.
 * @param {any} env
 * @param {string} chatId
 * @param {Blob} photoBlob
 * @param {string} caption
 * @param {Record<string, unknown> | null} replyMarkup
 */
async function telegramSendPhoto(env, chatId, photoBlob, caption, replyMarkup) {
  const token = String(env.BOT_TOKEN || "").trim();
  if (!token) {
    return { ok: false, status: 503, description: "Relay bot token not configured." };
  }
  const form = new FormData();
  form.append("chat_id", chatId);
  form.append("photo", photoBlob, "alert.jpg");
  form.append("caption", caption.slice(0, 1024));
  if (replyMarkup) {
    form.append("reply_markup", JSON.stringify(replyMarkup));
  }

  let resp;
  try {
    resp = await fetch(`${TELEGRAM_API_BASE}/bot${token}/sendPhoto`, {
      method: "POST",
      body: form,
    });
  } catch (err) {
    logJson("error", {
      event: "telegram_send_photo_failed",
      error: err instanceof Error ? err.name : "network_error",
    });
    return { ok: false, status: 502, description: "Telegram unreachable." };
  }

  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  if (!resp.ok || !data || data.ok !== true) {
    const retryAfter = Number(data?.parameters?.retry_after || 0);
    const description = String(data?.description || `HTTP ${resp.status}`).slice(0, 160);
    logJson("error", {
      event: "telegram_send_photo_error",
      status: resp.status,
      retry_after: retryAfter || undefined,
    });
    return { ok: false, status: resp.status, description, retryAfter };
  }
  return { ok: true, result: data.result, status: resp.status };
}

/**
 * Check JPEG SOI signature bytes (`FF D8 FF`).
 * @param {Blob} blob
 * @returns {Promise<boolean>}
 */
async function looksLikeJpeg(blob) {
  if (!blob || blob.size < 4) return false;
  const header = new Uint8Array(await blob.slice(0, 3).arrayBuffer());
  return header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff;
}

/**
 * Create and store a fresh single-use pairing code hash for a device.
 * @param {any} db
 * @param {string} deviceId
 * @param {number} ttlSeconds
 * @param {number} now
 * @returns {Promise<{pair_code: string, expires_at: number}>}
 */
async function issuePairingCode(db, deviceId, ttlSeconds, now) {
  const pairCode = randomPairCode();
  const codeHash = await sha256Hex(pairCode);
  const expiresAt = now + ttlSeconds;

  // Invalidate prior unused pairing codes for this device & purge expired rows.
  await db
    .prepare("DELETE FROM pairing_codes WHERE device_id = ? OR expires_at <= ?")
    .bind(deviceId, now)
    .run();

  await db
    .prepare(
      "INSERT INTO pairing_codes (code_hash, device_id, expires_at, used_at, created_at) VALUES (?, ?, ?, NULL, ?)"
    )
    .bind(codeHash, deviceId, expiresAt, now)
    .run();

  return { pair_code: pairCode, expires_at: expiresAt };
}

/**
 * Build Telegram display name (prefer @username, fallback to first_name).
 * @param {any} from
 * @returns {string}
 */
function formatTelegramUser(from) {
  const username = String(from?.username || "").trim();
  if (username) return `@${username.replace(/^@/, "")}`;
  const first = String(from?.first_name || "").trim();
  return first.slice(0, 64) || "Telegram user";
}

/**
 * Format safe short text for Telegram captions/messages.
 * @param {unknown} raw
 * @param {number} maxLen
 * @param {string} fallback
 * @returns {string}
 */
function cleanText(raw, maxLen, fallback) {
  const cleaned = String(raw ?? "")
    .replace(/[\r\n\t]+/g, " ")
    .trim()
    .slice(0, maxLen);
  return cleaned || fallback;
}

/**
 * Handle POST /register
 * @param {Request} request
 * @param {any} env
 */
async function handleRegister(request, env) {
  const now = nowSec();
  const ipRaw = request.headers.get("CF-Connecting-IP") || "unknown";
  const ipBucket = `reg:${await sha256Hex(ipRaw)}`;
  const regLimit = envInt(env.REGISTER_RATE_LIMIT, 5);
  const regWindow = envInt(env.REGISTER_RATE_WINDOW_SECONDS, 600);

  const rl = await checkRateLimit(env.DB, ipBucket, regLimit, regWindow, now);
  if (!rl.allowed) {
    return jsonResponse(
      { error: "Too many registrations. Try again later.", retry_after: rl.retryAfter },
      429
    );
  }

  const deviceId = crypto.randomUUID();
  const deviceSecret = randomToken(32); // 192 bits of entropy from CSPRNG
  const secretHash = await sha256Hex(deviceSecret);
  const pairTtl = envInt(env.PAIR_CODE_TTL_SECONDS, 600);

  await env.DB.prepare(
    "INSERT INTO devices (device_id, secret_hash, chat_id, telegram_username, paired_at, last_alert_at, created_at) VALUES (?, ?, NULL, NULL, NULL, NULL, ?)"
  )
    .bind(deviceId, secretHash, now)
    .run();

  const { pair_code: pairCode, expires_at: expiresAt } = await issuePairingCode(
    env.DB,
    deviceId,
    pairTtl,
    now
  );

  logJson("log", { event: "device_registered", device_id: deviceId });
  return jsonResponse(
    {
      device_id: deviceId,
      device_secret: deviceSecret,
      pair_code: pairCode,
      expires_at: expiresAt,
    },
    201
  );
}

/**
 * Handle POST /pair-code (authenticated) — mint fresh single-use 10-min code.
 * @param {Request} request
 * @param {any} env
 */
async function handleNewPairCode(request, env) {
  const device = await authenticateDevice(request, env.DB);
  const now = nowSec();
  const limit = envInt(env.PAIR_RATE_LIMIT, 10);
  const windowSec = envInt(env.PAIR_RATE_WINDOW_SECONDS, 600);
  const rl = await checkRateLimit(
    env.DB,
    `pair:${device.device_id}`,
    limit,
    windowSec,
    now
  );
  if (!rl.allowed) {
    return jsonResponse(
      { error: "Too many pairing code requests.", retry_after: rl.retryAfter },
      429
    );
  }
  const pairTtl = envInt(env.PAIR_CODE_TTL_SECONDS, 600);
  const issued = await issuePairingCode(env.DB, String(device.device_id), pairTtl, now);
  return jsonResponse(issued, 200);
}

/**
 * Handle GET /pair-status (authenticated)
 * @param {Request} request
 * @param {any} env
 */
async function handlePairStatus(request, env) {
  const device = await authenticateDevice(request, env.DB);
  return jsonResponse({
    paired: Boolean(device.chat_id),
    telegram_username: device.telegram_username || "",
    paired_at: device.paired_at || null,
  });
}

/**
 * Handle POST /unlink (authenticated)
 * @param {Request} request
 * @param {any} env
 */
async function handleUnlink(request, env) {
  const device = await authenticateDevice(request, env.DB);
  const now = nowSec();
  await env.DB.prepare(
    "UPDATE devices SET chat_id = NULL, telegram_username = NULL, paired_at = NULL WHERE device_id = ?"
  )
    .bind(device.device_id)
    .run();
  await env.DB.prepare(
    "UPDATE alerts SET status = 'expired', acted_at = COALESCE(acted_at, ?) WHERE device_id = ? AND status IN ('pending', 'lock_requested')"
  )
    .bind(now, device.device_id)
    .run();
  await env.DB.prepare("DELETE FROM pairing_codes WHERE device_id = ?")
    .bind(device.device_id)
    .run();
  return jsonResponse({ ok: true, paired: false });
}

/**
 * Handle POST /alert (authenticated, multipart/form-data or test JSON).
 * Never stores photo bytes.
 * @param {Request} request
 * @param {any} env
 */
async function handleAlert(request, env) {
  const device = await authenticateDevice(request, env.DB);
  if (!device.chat_id) {
    return jsonResponse({ error: "Device is not paired with Telegram." }, 409);
  }
  const now = nowSec();
  const alertLimit = envInt(env.ALERT_RATE_LIMIT, 10);
  const alertWindow = envInt(env.ALERT_RATE_WINDOW_SECONDS, 600);
  const rl = await checkRateLimit(
    env.DB,
    `alert:${device.device_id}`,
    alertLimit,
    alertWindow,
    now
  );
  if (!rl.allowed) {
    return jsonResponse(
      { error: "Alert rate limit reached.", retry_after: rl.retryAfter },
      429
    );
  }

  const maxPhotoBytes = envInt(env.MAX_PHOTO_BYTES, 1_572_864);
  const contentType = (request.headers.get("Content-Type") || "").toLowerCase();
  const contentLength = Number.parseInt(
    request.headers.get("Content-Length") || "0",
    10
  );
  if (Number.isFinite(contentLength) && contentLength > maxPhotoBytes + 16_384) {
    return jsonResponse({ error: "Photo payload too large." }, 413);
  }

  const alertTtl = envInt(env.ALERT_TTL_SECONDS, 120);
  const chatId = String(device.chat_id);

  if (!contentType.includes("multipart/form-data")) {
    return jsonResponse(
      { error: "Expected multipart/form-data with a JPEG 'photo' field." },
      415
    );
  }

  let form;
  try {
    form = await request.formData();
  } catch {
    return jsonResponse({ error: "Invalid multipart form data." }, 400);
  }

  const photo = form.get("photo");
  if (!photo || typeof photo === "string" || typeof photo.arrayBuffer !== "function") {
    return jsonResponse({ error: "Missing JPEG 'photo' file." }, 400);
  }
  if (photo.size > maxPhotoBytes) {
    return jsonResponse({ error: "Photo exceeds maximum allowed size." }, 413);
  }
  if (!(await looksLikeJpeg(photo))) {
    return jsonResponse({ error: "Photo must be a valid JPEG." }, 400);
  }

  const isTest = String(form.get("is_test") || "") === "1";
  const localTime = cleanText(form.get("local_time"), 64, "Unknown time");
  const label = cleanText(form.get("label"), 64, "Unidentified person");

  if (isTest) {
    const caption = `A.U.R.A Room Watch — Test alert\nTime: ${localTime}\nTelegram alerts are connected.`;
    const tg = await telegramSendPhoto(env, chatId, photo, caption, null);
    if (!tg.ok) {
      const status = tg.status === 429 ? 429 : 502;
      return jsonResponse(
        { error: tg.description || "Telegram delivery failed.", retry_after: tg.retryAfter || 0 },
        status
      );
    }
    return jsonResponse({ ok: true, test: true });
  }

  const alertId = crypto.randomUUID();
  const expiresAt = now + alertTtl;
  const caption = `Room Watch alert: ${label}\nTime: ${localTime}\nLock this PC? (expires in ${Math.round(alertTtl / 60)} min)`;
  const replyMarkup = {
    inline_keyboard: [
      [
        { text: "YES, lock", callback_data: `lock:${alertId}` },
        { text: "NO", callback_data: `dismiss:${alertId}` },
      ],
    ],
  };

  // Prune old expired alerts opportunistically so D1 stays small.
  await env.DB.prepare("DELETE FROM alerts WHERE expires_at < ?")
    .bind(now - 86_400)
    .run();

  const tg = await telegramSendPhoto(env, chatId, photo, caption, replyMarkup);
  if (!tg.ok) {
    const status = tg.status === 429 ? 429 : 502;
    return jsonResponse(
      { error: tg.description || "Telegram delivery failed.", retry_after: tg.retryAfter || 0 },
      status
    );
  }

  const messageId = Number.isInteger(tg.result?.message_id)
    ? tg.result.message_id
    : null;

  await env.DB.prepare(
    "INSERT INTO alerts (alert_id, device_id, chat_id, message_id, label, status, action, error_text, created_at, expires_at, acted_at, acked_at) VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, ?, NULL, NULL)"
  )
    .bind(alertId, device.device_id, chatId, messageId, label, now, expiresAt)
    .run();

  await env.DB.prepare("UPDATE devices SET last_alert_at = ? WHERE device_id = ?")
    .bind(now, device.device_id)
    .run();

  logJson("log", {
    event: "alert_sent",
    device_id: device.device_id,
    alert_id: alertId,
    label,
  });

  return jsonResponse({ ok: true, alert_id: alertId, expires_at: expiresAt }, 201);
}

/**
 * Handle POST /test-alert (authenticated, JSON — sends text-only confirmation
 * if no camera photo is provided, keeping tests effortless).
 * @param {Request} request
 * @param {any} env
 */
async function handleTestAlert(request, env) {
  const device = await authenticateDevice(request, env.DB);
  if (!device.chat_id) {
    return jsonResponse({ error: "Device is not paired with Telegram." }, 409);
  }
  const now = nowSec();
  const alertLimit = envInt(env.ALERT_RATE_LIMIT, 10);
  const alertWindow = envInt(env.ALERT_RATE_WINDOW_SECONDS, 600);
  const rl = await checkRateLimit(
    env.DB,
    `alert:${device.device_id}`,
    alertLimit,
    alertWindow,
    now
  );
  if (!rl.allowed) {
    return jsonResponse(
      { error: "Alert rate limit reached.", retry_after: rl.retryAfter },
      429
    );
  }
  const body = await readBoundedJson(request);
  const localTime = cleanText(body?.local_time, 64, "Unknown time");
  const tg = await telegramJson(env, "sendMessage", {
    chat_id: String(device.chat_id),
    text: `A.U.R.A Room Watch — Test alert\nTime: ${localTime}\nTelegram alerts are connected.`,
  });
  if (!tg.ok) {
    const status = tg.status === 429 ? 429 : 502;
    return jsonResponse(
      { error: tg.description || "Telegram delivery failed.", retry_after: tg.retryAfter || 0 },
      status
    );
  }
  return jsonResponse({ ok: true, test: true });
}

/**
 * Handle GET /commands (authenticated) — returns active unexpired lock requests.
 * @param {Request} request
 * @param {any} env
 */
async function handleGetCommands(request, env) {
  const device = await authenticateDevice(request, env.DB);
  const now = nowSec();

  // Expire any stale pending/lock_requested alerts for this device first.
  await env.DB.prepare(
    "UPDATE alerts SET status = 'expired' WHERE device_id = ? AND status IN ('pending', 'lock_requested') AND expires_at <= ?"
  )
    .bind(device.device_id, now)
    .run();

  const res = await env.DB.prepare(
    "SELECT alert_id, expires_at FROM alerts WHERE device_id = ? AND status = 'lock_requested' AND expires_at > ? ORDER BY created_at ASC LIMIT 5"
  )
    .bind(device.device_id, now)
    .all();

  const rows = Array.isArray(res?.results) ? res.results : [];
  const commands = rows.map((r) => ({
    alert_id: String(r.alert_id),
    action: "lock",
    expires_at: Number(r.expires_at),
  }));
  return jsonResponse({ commands });
}

/**
 * Handle POST /ack (authenticated) — confirms lock success or failure.
 * Replies "PC locked" ONLY on success.
 * @param {Request} request
 * @param {any} env
 */
async function handleAck(request, env) {
  const device = await authenticateDevice(request, env.DB);
  const body = await readBoundedJson(request);
  const alertId = cleanText(body?.alert_id, 128, "");
  const status = cleanText(body?.status, 32, "").toLowerCase();
  const errorText = cleanText(body?.error, 200, "Unknown error");

  if (!alertId || (status !== "locked" && status !== "failed")) {
    return jsonResponse(
      { error: "Expected alert_id and status ('locked' or 'failed')." },
      400
    );
  }

  const now = nowSec();
  const alert = await env.DB.prepare(
    "SELECT alert_id, device_id, chat_id, message_id, status FROM alerts WHERE alert_id = ? AND device_id = ?"
  )
    .bind(alertId, device.device_id)
    .first();

  if (!alert) {
    return jsonResponse({ error: "Alert not found." }, 404);
  }

  const newStatus = status === "locked" ? "locked" : "lock_failed";
  const update = await env.DB.prepare(
    "UPDATE alerts SET status = ?, error_text = ?, acked_at = ? WHERE alert_id = ? AND device_id = ? AND status = 'lock_requested'"
  )
    .bind(newStatus, status === "failed" ? errorText : null, now, alertId, device.device_id)
    .run();

  if (!update?.meta?.changes) {
    return jsonResponse({ ok: false, error: "Alert already acknowledged or expired." }, 409);
  }

  const text =
    status === "locked"
      ? "PC locked"
      : `Could not lock PC: ${errorText}`;

  const msgPayload = {
    chat_id: String(alert.chat_id),
    text,
  };
  if (alert.message_id != null) {
    msgPayload.reply_to_message_id = Number(alert.message_id);
  }
  await telegramJson(env, "sendMessage", msgPayload);

  logJson("log", {
    event: "alert_acked",
    device_id: device.device_id,
    alert_id: alertId,
    status: newStatus,
  });

  return jsonResponse({ ok: true, status: newStatus });
}

/**
 * Remove inline buttons from a previously sent alert photo.
 * @param {any} env
 * @param {string} chatId
 * @param {number | null} messageId
 */
async function removeButtons(env, chatId, messageId) {
  if (messageId == null) return;
  await telegramJson(env, "editMessageReplyMarkup", {
    chat_id: chatId,
    message_id: Number(messageId),
    reply_markup: { inline_keyboard: [] },
  });
}

/**
 * Process Telegram bot commands (/start, /status, /unlink).
 * @param {any} env
 * @param {any} message
 */
async function handleTelegramMessage(env, message) {
  const chatId = String(message?.chat?.id ?? "").trim();
  const chatType = String(message?.chat?.type || "");
  const text = String(message?.text || "").trim();
  if (!chatId || !text || chatType !== "private") {
    return;
  }

  const now = nowSec();
  if (text.startsWith("/start")) {
    const parts = text.split(/\s+/);
    const code = parts.length >= 2 ? parts[1].trim() : "";
    if (!code) {
      await telegramJson(env, "sendMessage", {
        chat_id: chatId,
        text: "Open A.U.R.A → Room Watch alerts and scan the QR code or click the pairing link to connect this chat.",
      });
      return;
    }

    if (!/^[A-Za-z0-9_-]{8,64}$/.test(code)) {
      await telegramJson(env, "sendMessage", {
        chat_id: chatId,
        text: "That pairing code is invalid. Generate a fresh code in A.U.R.A.",
      });
      return;
    }

    const codeHash = await sha256Hex(code);
    const pairRow = await env.DB.prepare(
      "SELECT code_hash, device_id, expires_at, used_at FROM pairing_codes WHERE code_hash = ?"
    )
      .bind(codeHash)
      .first();

    if (!pairRow || pairRow.used_at != null || Number(pairRow.expires_at) <= now) {
      await telegramJson(env, "sendMessage", {
        chat_id: chatId,
        text: "That pairing code has expired or was already used. Generate a new code in A.U.R.A.",
      });
      return;
    }

    // Consume single-use code atomically.
    const consumed = await env.DB.prepare(
      "UPDATE pairing_codes SET used_at = ? WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?"
    )
      .bind(now, codeHash, now)
      .run();

    if (!consumed?.meta?.changes) {
      await telegramJson(env, "sendMessage", {
        chat_id: chatId,
        text: "That pairing code has expired or was already used. Generate a new code in A.U.R.A.",
      });
      return;
    }

    const tgUser = formatTelegramUser(message?.from);
    // Clear any previous pairing for this chat so /status & /unlink map 1:1.
    await env.DB.prepare(
      "UPDATE devices SET chat_id = NULL, telegram_username = NULL, paired_at = NULL WHERE chat_id = ? AND device_id != ?"
    )
      .bind(chatId, pairRow.device_id)
      .run();

    await env.DB.prepare(
      "UPDATE devices SET chat_id = ?, telegram_username = ?, paired_at = ? WHERE device_id = ?"
    )
      .bind(chatId, tgUser, now, pairRow.device_id)
      .run();

    await telegramJson(env, "sendMessage", {
      chat_id: chatId,
      text: "Paired with A.U.R.A Room Watch alerts. You can use /status to check the link or /unlink to disconnect.",
    });
    logJson("log", { event: "device_paired", device_id: pairRow.device_id });
    return;
  }

  if (text.startsWith("/status")) {
    const dev = await env.DB.prepare(
      "SELECT device_id, paired_at, last_alert_at FROM devices WHERE chat_id = ?"
    )
      .bind(chatId)
      .first();
    if (!dev) {
      await telegramJson(env, "sendMessage", {
        chat_id: chatId,
        text: "This chat is not currently linked to any A.U.R.A PC.",
      });
      return;
    }
    const lastAlert = dev.last_alert_at
      ? new Date(Number(dev.last_alert_at) * 1000).toISOString().replace("T", " ").slice(0, 19) + " UTC"
      : "None yet";
    await telegramJson(env, "sendMessage", {
      chat_id: chatId,
      text: `Linked to A.U.R.A Room Watch.\nLast alert: ${lastAlert}\nNote: alerts only arrive while your PC is awake, online, and Room Watch alerts are enabled.`,
    });
    return;
  }

  if (text.startsWith("/unlink")) {
    const dev = await env.DB.prepare(
      "SELECT device_id FROM devices WHERE chat_id = ?"
    )
      .bind(chatId)
      .first();
    if (!dev) {
      await telegramJson(env, "sendMessage", {
        chat_id: chatId,
        text: "This chat is not currently linked to any A.U.R.A PC.",
      });
      return;
    }
    await env.DB.prepare(
      "UPDATE devices SET chat_id = NULL, telegram_username = NULL, paired_at = NULL WHERE device_id = ?"
    )
      .bind(dev.device_id)
      .run();
    await env.DB.prepare(
      "UPDATE alerts SET status = 'expired', acted_at = COALESCE(acted_at, ?) WHERE device_id = ? AND status IN ('pending', 'lock_requested')"
    )
      .bind(now, dev.device_id)
      .run();
    await telegramJson(env, "sendMessage", {
      chat_id: chatId,
      text: "Unlinked from A.U.R.A Room Watch alerts. You will no longer receive alerts from that PC.",
    });
    logJson("log", { event: "device_unlinked_via_telegram", device_id: dev.device_id });
  }
}

/**
 * Process Telegram inline keyboard callback queries.
 * @param {any} env
 * @param {any} cq
 */
async function handleCallbackQuery(env, cq) {
  const cqId = String(cq?.id || "").trim();
  const chatId = String(cq?.message?.chat?.id ?? "").trim();
  const fromId = String(cq?.from?.id ?? "").trim();
  const messageId = Number.isInteger(cq?.message?.message_id)
    ? cq.message.message_id
    : null;
  const data = String(cq?.data || "").trim();

  if (!cqId) return;

  const match = /^(lock|dismiss):([0-9a-f-]{8,64})$/i.exec(data);
  if (!match || !chatId || fromId !== chatId) {
    await telegramJson(env, "answerCallbackQuery", {
      callback_query_id: cqId,
      text: "Invalid or unauthorized request.",
      show_alert: true,
    });
    return;
  }

  const action = match[1].toLowerCase();
  const alertId = match[2];
  const now = nowSec();

  const alert = await env.DB.prepare(
    "SELECT a.alert_id, a.device_id, a.chat_id, a.message_id, a.status, a.expires_at, d.chat_id AS current_chat_id " +
      "FROM alerts a JOIN devices d ON d.device_id = a.device_id WHERE a.alert_id = ?"
  )
    .bind(alertId)
    .first();

  if (!alert) {
    await telegramJson(env, "answerCallbackQuery", {
      callback_query_id: cqId,
      text: "Alert expired",
      show_alert: false,
    });
    await removeButtons(env, chatId, messageId);
    return;
  }

  // Only accept taps from the device's currently paired chat.
  if (
    !alert.current_chat_id ||
    String(alert.current_chat_id) !== chatId ||
    String(alert.chat_id) !== chatId
  ) {
    await telegramJson(env, "answerCallbackQuery", {
      callback_query_id: cqId,
      text: "Not authorized for this PC.",
      show_alert: true,
    });
    return;
  }

  // Expired alert — reply "Alert expired" and strip buttons.
  if (Number(alert.expires_at) <= now || alert.status === "expired") {
    if (alert.status === "pending" || alert.status === "lock_requested") {
      await env.DB.prepare(
        "UPDATE alerts SET status = 'expired' WHERE alert_id = ? AND status IN ('pending', 'lock_requested')"
      )
        .bind(alertId)
        .run();
    }
    await telegramJson(env, "answerCallbackQuery", {
      callback_query_id: cqId,
      text: "Alert expired",
      show_alert: false,
    });
    await removeButtons(env, chatId, messageId ?? alert.message_id);
    await telegramJson(env, "sendMessage", {
      chat_id: chatId,
      text: "Alert expired",
      ...(messageId != null ? { reply_to_message_id: messageId } : {}),
    });
    return;
  }

  // Atomic single-use transition.
  const nextStatus = action === "lock" ? "lock_requested" : "dismissed";
  const update = await env.DB.prepare(
    "UPDATE alerts SET status = ?, action = ?, acted_at = ? WHERE alert_id = ? AND status = 'pending' AND expires_at > ?"
  )
    .bind(nextStatus, action, now, alertId, now)
    .run();

  if (!update?.meta?.changes) {
    await telegramJson(env, "answerCallbackQuery", {
      callback_query_id: cqId,
      text: "Alert already handled",
      show_alert: false,
    });
    await removeButtons(env, chatId, messageId ?? alert.message_id);
    return;
  }

  const replyText =
    action === "lock" ? "Lock request sent" : "Alert dismissed";
  await telegramJson(env, "answerCallbackQuery", {
    callback_query_id: cqId,
    text: replyText,
    show_alert: false,
  });
  await removeButtons(env, chatId, messageId ?? alert.message_id);
  await telegramJson(env, "sendMessage", {
    chat_id: chatId,
    text:
      action === "lock"
        ? "Lock request sent"
        : "Alert dismissed — PC left unlocked.",
    ...(messageId != null ? { reply_to_message_id: messageId } : {}),
  });
}

/**
 * Handle POST /telegram/webhook
 * Must verify `X-Telegram-Bot-Api-Secret-Token` on EVERY request.
 * @param {Request} request
 * @param {any} env
 */
async function handleTelegramWebhook(request, env) {
  const expectedSecret = String(env.WEBHOOK_SECRET || "").trim();
  if (!expectedSecret) {
    logJson("error", { event: "webhook_secret_missing" });
    return jsonResponse({ error: "Webhook not configured." }, 503);
  }
  const providedSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
  const valid = await timingSafeStringEqual(providedSecret, expectedSecret);
  if (!valid) {
    return jsonResponse({ error: "Unauthorized webhook call." }, 401);
  }

  const update = await readBoundedJson(request);
  if (!update || typeof update !== "object") {
    return jsonResponse({ ok: true });
  }

  if (update.callback_query) {
    await handleCallbackQuery(env, update.callback_query);
  } else if (update.message) {
    await handleTelegramMessage(env, update.message);
  }

  return jsonResponse({ ok: true });
}

export default {
  /**
   * @param {Request} request
   * @param {any} env
   * @returns {Promise<Response>}
   */
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method.toUpperCase();

    try {
      if (method === "GET" && path === "/health") {
        return jsonResponse({ ok: true, service: "aura-roomwatch-relay" });
      }
      if (method === "POST" && path === "/register") {
        return await handleRegister(request, env);
      }
      if (method === "POST" && path === "/pair-code") {
        return await handleNewPairCode(request, env);
      }
      if (method === "GET" && path === "/pair-status") {
        return await handlePairStatus(request, env);
      }
      if (method === "POST" && path === "/unlink") {
        return await handleUnlink(request, env);
      }
      if (method === "POST" && path === "/alert") {
        return await handleAlert(request, env);
      }
      if (method === "POST" && path === "/test-alert") {
        return await handleTestAlert(request, env);
      }
      if (method === "GET" && path === "/commands") {
        return await handleGetCommands(request, env);
      }
      if (method === "POST" && path === "/ack") {
        return await handleAck(request, env);
      }
      if (method === "POST" && path === "/telegram/webhook") {
        return await handleTelegramWebhook(request, env);
      }
      return jsonResponse({ error: "Not found." }, 404);
    } catch (err) {
      if (err instanceof HttpError) {
        const payload = { error: err.message };
        if (err.retryAfter) payload.retry_after = err.retryAfter;
        return jsonResponse(payload, err.status);
      }
      if (isQuotaError(err)) {
        logJson("error", { event: "quota_exceeded", path });
        return jsonResponse(
          { error: "Service quota temporarily reached. Try again later." },
          429
        );
      }
      logJson("error", {
        event: "unhandled_error",
        path,
        error: err instanceof Error ? err.name : "error",
      });
      return jsonResponse({ error: "Internal server error." }, 500);
    }
  },
};
