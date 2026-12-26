import assert from "node:assert/strict";
import nodeCrypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { afterEach, beforeEach, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import worker from "../src/index.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCHEMA_SQL = fs.readFileSync(
  path.join(__dirname, "..", "schema.sql"),
  "utf8"
);

// Polyfill Cloudflare Workers' crypto.subtle.timingSafeEqual inside Node tests.
if (typeof globalThis.crypto.subtle.timingSafeEqual !== "function") {
  globalThis.crypto.subtle.timingSafeEqual = (a, b) => {
    const ba = a instanceof ArrayBuffer ? new Uint8Array(a) : new Uint8Array(a.buffer, a.byteOffset, a.byteLength);
    const bb = b instanceof ArrayBuffer ? new Uint8Array(b) : new Uint8Array(b.buffer, b.byteOffset, b.byteLength);
    if (ba.byteLength !== bb.byteLength) return false;
    return nodeCrypto.timingSafeEqual(ba, bb);
  };
}

class MockD1Statement {
  constructor(db, sql, params = []) {
    this._db = db;
    this._sql = sql;
    this._params = params;
  }
  bind(...params) {
    return new MockD1Statement(this._db, this._sql, params);
  }
  async first() {
    const stmt = this._db.prepare(this._sql);
    const row = stmt.get(...this._params);
    return row ?? null;
  }
  async all() {
    const stmt = this._db.prepare(this._sql);
    return { results: stmt.all(...this._params) };
  }
  async run() {
    const stmt = this._db.prepare(this._sql);
    const info = stmt.run(...this._params);
    return { meta: { changes: Number(info.changes ?? 0) } };
  }
}

function createMockD1() {
  const db = new DatabaseSync(":memory:");
  db.exec("PRAGMA foreign_keys = ON;");
  db.exec(SCHEMA_SQL);
  return {
    raw: db,
    prepare(sql) {
      return new MockD1Statement(db, sql);
    },
  };
}

function makeFakeJpeg() {
  // Minimal JPEG header bytes + filler (never stored by relay).
  return new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0x01]);
}

function makeEnv(overrides = {}) {
  return {
    DB: createMockD1(),
    BOT_TOKEN: "123456:TEST_BOT_TOKEN_DO_NOT_LOG",
    WEBHOOK_SECRET: "whsec_test_secret_value_1234",
    ALERT_TTL_SECONDS: "120",
    PAIR_CODE_TTL_SECONDS: "600",
    REGISTER_RATE_LIMIT: "5",
    REGISTER_RATE_WINDOW_SECONDS: "600",
    ALERT_RATE_LIMIT: "10",
    ALERT_RATE_WINDOW_SECONDS: "600",
    PAIR_RATE_LIMIT: "10",
    PAIR_RATE_WINDOW_SECONDS: "600",
    MAX_PHOTO_BYTES: "1572864",
    ...overrides,
  };
}

async function req(env, method, pathname, { headers = {}, body = undefined } = {}) {
  const url = `https://relay.example.workers.dev${pathname}`;
  const init = { method, headers: { ...headers } };
  if (body !== undefined) {
    init.body = body;
  }
  return worker.fetch(new Request(url, init), env);
}

describe("A.U.R.A Room Watch Telegram Relay", () => {
  let realFetch;
  let telegramCalls;
  let nextMessageId;
  let realDateNow;
  let fakeNowMs;

  beforeEach(() => {
    realFetch = globalThis.fetch;
    realDateNow = Date.now;
    fakeNowMs = 1_760_000_000_000;
    Date.now = () => fakeNowMs;

    telegramCalls = [];
    nextMessageId = 100;

    globalThis.fetch = async (url, init = {}) => {
      const urlStr = String(url);
      const methodMatch = /\/bot[^/]+\/([A-Za-z]+)$/.exec(urlStr);
      const method = methodMatch ? methodMatch[1] : "unknown";
      let payload = null;
      if (init.body instanceof FormData) {
        payload = {};
        for (const [k, v] of init.body.entries()) {
          if (typeof v === "string") {
            payload[k] = v;
          } else {
            payload[k] = { filename: v.name, size: v.size, type: v.type };
          }
        }
      } else if (typeof init.body === "string") {
        payload = JSON.parse(init.body);
      }
      telegramCalls.push({ method, payload });

      if (method === "sendPhoto" || method === "sendMessage") {
        nextMessageId += 1;
        return new Response(
          JSON.stringify({ ok: true, result: { message_id: nextMessageId } }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    };
  });

  afterEach(() => {
    globalThis.fetch = realFetch;
    Date.now = realDateNow;
  });

  async function registerAndPair(env, chatId = 555001, username = "alice") {
    const regResp = await req(env, "POST", "/register", {
      headers: { "CF-Connecting-IP": "198.51.100.1" },
    });
    assert.equal(regResp.status, 201);
    const reg = await regResp.json();
    assert.ok(reg.device_id);
    assert.ok(reg.device_secret);
    assert.ok(reg.pair_code);
    assert.match(reg.pair_code, /^[A-Za-z0-9_-]{8,64}$/);

    // Ensure plaintext device secret and pairing code are NOT stored in D1.
    const devRow = env.DB.raw
      .prepare("SELECT secret_hash FROM devices WHERE device_id = ?")
      .get(reg.device_id);
    assert.notEqual(devRow.secret_hash, reg.device_secret);
    assert.equal(devRow.secret_hash.length, 64);
    const pairRow = env.DB.raw
      .prepare("SELECT code_hash FROM pairing_codes WHERE device_id = ?")
      .get(reg.device_id);
    assert.notEqual(pairRow.code_hash, reg.pair_code);

    const whResp = await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        message: {
          chat: { id: chatId, type: "private" },
          from: { id: chatId, username, first_name: "Alice" },
          text: `/start ${reg.pair_code}`,
        },
      }),
    });
    assert.equal(whResp.status, 200);
    return reg;
  }

  function authHeaders(reg) {
    return {
      "X-Device-Id": reg.device_id,
      "X-Device-Secret": reg.device_secret,
    };
  }

  async function sendAlert(env, reg, label = "Unknown person") {
    const form = new FormData();
    form.append("photo", new Blob([makeFakeJpeg()], { type: "image/jpeg" }), "alert.jpg");
    form.append("local_time", "2026-12-23 14:05:10");
    form.append("label", label);
    const resp = await req(env, "POST", "/alert", {
      headers: authHeaders(reg),
      body: form,
    });
    return resp;
  }

  it("health check returns ok without secrets", async () => {
    const env = makeEnv();
    const resp = await req(env, "GET", "/health");
    assert.equal(resp.status, 200);
    const body = await resp.json();
    assert.deepEqual(body, { ok: true, service: "aura-roomwatch-relay" });
  });

  it("rejects webhook requests with missing or wrong secret token", async () => {
    const env = makeEnv();
    const r1 = await req(env, "POST", "/telegram/webhook", {
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: { text: "/status" } }),
    });
    assert.equal(r1.status, 401);

    const r2 = await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": "wrong_secret",
      },
      body: JSON.stringify({ message: { text: "/status" } }),
    });
    assert.equal(r2.status, 401);
    assert.equal(telegramCalls.length, 0);
  });

  it("pairs via single-use code, rejects replay & expired codes, and exposes username", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env, 1001, "owner_tg");

    const statusResp = await req(env, "GET", "/pair-status", {
      headers: authHeaders(reg),
    });
    assert.equal(statusResp.status, 200);
    const status = await statusResp.json();
    assert.equal(status.paired, true);
    assert.equal(status.telegram_username, "@owner_tg");

    // Replay same pairing code from attacker chat must fail.
    telegramCalls.length = 0;
    const replayResp = await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        message: {
          chat: { id: 9999, type: "private" },
          from: { id: 9999, username: "attacker" },
          text: `/start ${reg.pair_code}`,
        },
      }),
    });
    assert.equal(replayResp.status, 200);
    assert.match(telegramCalls[0].payload.text, /expired or was already used/i);

    const afterStatus = await (
      await req(env, "GET", "/pair-status", { headers: authHeaders(reg) })
    ).json();
    assert.equal(afterStatus.telegram_username, "@owner_tg");

    // New pairing code expires after 10 minutes.
    const nextCodeResp = await req(env, "POST", "/pair-code", {
      headers: authHeaders(reg),
    });
    assert.equal(nextCodeResp.status, 200);
    const nextCode = await nextCodeResp.json();
    fakeNowMs += 601_000;
    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        message: {
          chat: { id: 2002, type: "private" },
          from: { id: 2002, username: "late_user" },
          text: `/start ${nextCode.pair_code}`,
        },
      }),
    });
    assert.match(telegramCalls[0].payload.text, /expired or was already used/i);
  });

  it("supports /status and /unlink from paired chat", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env, 4242, "carol");
    telegramCalls.length = 0;

    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        message: { chat: { id: 4242, type: "private" }, text: "/status" },
      }),
    });
    assert.match(telegramCalls[0].payload.text, /Linked to A\.U\.R\.A Room Watch/i);

    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        message: { chat: { id: 4242, type: "private" }, text: "/unlink" },
      }),
    });
    assert.match(telegramCalls[0].payload.text, /Unlinked/i);

    const status = await (
      await req(env, "GET", "/pair-status", { headers: authHeaders(reg) })
    ).json();
    assert.equal(status.paired, false);
  });

  it("rejects unauthenticated or wrong-secret device calls", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env);
    assert.equal((await req(env, "GET", "/commands")).status, 401);
    assert.equal(
      (
        await req(env, "GET", "/commands", {
          headers: { "X-Device-Id": reg.device_id, "X-Device-Secret": "bad" },
        })
      ).status,
      401
    );
    assert.equal(
      (
        await req(env, "POST", "/ack", {
          headers: { "X-Device-Id": reg.device_id, "X-Device-Secret": "bad" },
          body: JSON.stringify({ alert_id: "x", status: "locked" }),
        })
      ).status,
      401
    );
  });

  it("forwards JPEG without storing it, handles YES lock -> ack locked, and blocks replay", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env, 7001, "owner");
    telegramCalls.length = 0;

    const alertResp = await sendAlert(env, reg, "Unidentified person");
    assert.equal(alertResp.status, 201);
    const alert = await alertResp.json();
    assert.ok(alert.alert_id);

    // Verify sendPhoto was called with inline buttons and JPEG blob.
    assert.equal(telegramCalls[0].method, "sendPhoto");
    assert.equal(telegramCalls[0].payload.chat_id, "7001");
    assert.match(telegramCalls[0].payload.caption, /Unidentified person/);
    assert.match(telegramCalls[0].payload.caption, /2026-12-23 14:05:10/);
    const markup = JSON.parse(telegramCalls[0].payload.reply_markup);
    assert.equal(markup.inline_keyboard[0][0].text, "YES, lock");
    assert.equal(markup.inline_keyboard[0][1].text, "NO");

    // Confirm no photo bytes/columns exist in D1.
    const alertCols = env.DB.raw
      .prepare("PRAGMA table_info(alerts)")
      .all()
      .map((c) => c.name);
    assert.ok(!alertCols.includes("photo"));
    assert.ok(!alertCols.includes("image"));

    // Wrong chat tap is rejected without changing state or removing buttons.
    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        callback_query: {
          id: "cq_wrong",
          from: { id: 8888 },
          message: { chat: { id: 8888 }, message_id: 101 },
          data: `lock:${alert.alert_id}`,
        },
      }),
    });
    assert.equal(telegramCalls[0].method, "answerCallbackQuery");
    assert.match(telegramCalls[0].payload.text, /Not authorized/i);
    assert.equal(telegramCalls.length, 1);

    // Paired chat taps YES, lock -> "Lock request sent", buttons removed, NO "PC locked" yet!
    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        callback_query: {
          id: "cq_yes",
          from: { id: 7001 },
          message: { chat: { id: 7001 }, message_id: 101 },
          data: `lock:${alert.alert_id}`,
        },
      }),
    });
    const methods = telegramCalls.map((c) => c.method);
    assert.deepEqual(methods, ["answerCallbackQuery", "editMessageReplyMarkup", "sendMessage"]);
    assert.equal(telegramCalls[2].payload.text, "Lock request sent");
    assert.deepEqual(telegramCalls[1].payload.reply_markup, { inline_keyboard: [] });

    // Replayed tap on same alert is rejected.
    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        callback_query: {
          id: "cq_replay",
          from: { id: 7001 },
          message: { chat: { id: 7001 }, message_id: 101 },
          data: `lock:${alert.alert_id}`,
        },
      }),
    });
    assert.match(telegramCalls[0].payload.text, /already handled/i);

    // AURA polls GET /commands and receives the lock command.
    const cmds = await (
      await req(env, "GET", "/commands", { headers: authHeaders(reg) })
    ).json();
    assert.equal(cmds.commands.length, 1);
    assert.equal(cmds.commands[0].alert_id, alert.alert_id);
    assert.equal(cmds.commands[0].action, "lock");

    // AURA confirms lock success -> only now does relay reply "PC locked".
    telegramCalls.length = 0;
    const ackResp = await req(env, "POST", "/ack", {
      headers: { ...authHeaders(reg), "Content-Type": "application/json" },
      body: JSON.stringify({ alert_id: alert.alert_id, status: "locked" }),
    });
    assert.equal(ackResp.status, 200);
    assert.equal(telegramCalls[0].payload.text, "PC locked");

    // Commands queue is now empty and duplicate ack is rejected.
    const cmdsAfter = await (
      await req(env, "GET", "/commands", { headers: authHeaders(reg) })
    ).json();
    assert.equal(cmdsAfter.commands.length, 0);
    const dupAck = await req(env, "POST", "/ack", {
      headers: { ...authHeaders(reg), "Content-Type": "application/json" },
      body: JSON.stringify({ alert_id: alert.alert_id, status: "locked" }),
    });
    assert.equal(dupAck.status, 409);
  });

  it("reports lock failure cleanly on /ack failed", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env, 7002, "owner2");
    const alert = await (await sendAlert(env, reg)).json();

    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        callback_query: {
          id: "cq_yes2",
          from: { id: 7002 },
          message: { chat: { id: 7002 }, message_id: 101 },
          data: `lock:${alert.alert_id}`,
        },
      }),
    });

    telegramCalls.length = 0;
    const ackResp = await req(env, "POST", "/ack", {
      headers: { ...authHeaders(reg), "Content-Type": "application/json" },
      body: JSON.stringify({
        alert_id: alert.alert_id,
        status: "failed",
        error: "loginctl unavailable",
      }),
    });
    assert.equal(ackResp.status, 200);
    assert.match(telegramCalls[0].payload.text, /Could not lock PC: loginctl unavailable/);
  });

  it("handles NO dismiss and late expired taps", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env, 7003, "owner3");

    // NO dismiss
    const alert1 = await (await sendAlert(env, reg)).json();
    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        callback_query: {
          id: "cq_no",
          from: { id: 7003 },
          message: { chat: { id: 7003 }, message_id: 101 },
          data: `dismiss:${alert1.alert_id}`,
        },
      }),
    });
    assert.match(telegramCalls[2].payload.text, /dismissed/i);
    const cmds = await (
      await req(env, "GET", "/commands", { headers: authHeaders(reg) })
    ).json();
    assert.equal(cmds.commands.length, 0);

    // Late tap (> 2 minutes) -> "Alert expired"
    const alert2 = await (await sendAlert(env, reg)).json();
    fakeNowMs += 121_000;
    telegramCalls.length = 0;
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        callback_query: {
          id: "cq_late",
          from: { id: 7003 },
          message: { chat: { id: 7003 }, message_id: 103 },
          data: `lock:${alert2.alert_id}`,
        },
      }),
    });
    assert.equal(telegramCalls[0].payload.text, "Alert expired");
    assert.equal(telegramCalls[1].method, "editMessageReplyMarkup");
    assert.equal(telegramCalls[2].payload.text, "Alert expired");
    const cmdsLate = await (
      await req(env, "GET", "/commands", { headers: authHeaders(reg) })
    ).json();
    assert.equal(cmdsLate.commands.length, 0);
  });

  it("rate-limits registrations and alerts and handles D1 quota errors cleanly", async () => {
    const env = makeEnv({ REGISTER_RATE_LIMIT: "2", ALERT_RATE_LIMIT: "2" });

    const r1 = await req(env, "POST", "/register", {
      headers: { "CF-Connecting-IP": "203.0.113.9" },
    });
    const r2 = await req(env, "POST", "/register", {
      headers: { "CF-Connecting-IP": "203.0.113.9" },
    });
    const r3 = await req(env, "POST", "/register", {
      headers: { "CF-Connecting-IP": "203.0.113.9" },
    });
    assert.equal(r1.status, 201);
    assert.equal(r2.status, 201);
    assert.equal(r3.status, 429);

    const reg = await r1.json();
    await req(env, "POST", "/telegram/webhook", {
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        message: {
          chat: { id: 8001, type: "private" },
          from: { id: 8001, username: "rateuser" },
          text: `/start ${reg.pair_code}`,
        },
      }),
    });

    assert.equal((await sendAlert(env, reg)).status, 201);
    assert.equal((await sendAlert(env, reg)).status, 201);
    assert.equal((await sendAlert(env, reg)).status, 429);

    const quotaEnv = makeEnv({
      DB: {
        prepare() {
          throw new Error("D1_ERROR: daily rows written limit exceeded");
        },
      },
    });
    const qResp = await req(quotaEnv, "POST", "/register");
    assert.equal(qResp.status, 429);
    const qBody = await qResp.json();
    assert.match(qBody.error, /quota/i);
  });

  it("rejects non-JPEG uploads and supports /test-alert without lock buttons", async () => {
    const env = makeEnv();
    const reg = await registerAndPair(env, 9001, "tester");

    const badForm = new FormData();
    badForm.append("photo", new Blob([new Uint8Array([1, 2, 3, 4])], { type: "image/png" }), "bad.png");
    const badResp = await req(env, "POST", "/alert", {
      headers: authHeaders(reg),
      body: badForm,
    });
    assert.equal(badResp.status, 400);

    telegramCalls.length = 0;
    const testResp = await req(env, "POST", "/test-alert", {
      headers: { ...authHeaders(reg), "Content-Type": "application/json" },
      body: JSON.stringify({ local_time: "2026-12-23 14:10:00" }),
    });
    assert.equal(testResp.status, 200);
    assert.equal(telegramCalls[0].method, "sendMessage");
    assert.match(telegramCalls[0].payload.text, /Test alert/);
    assert.equal(telegramCalls[0].payload.reply_markup, undefined);
  });
});
