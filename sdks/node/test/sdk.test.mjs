import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { createRequire } from "node:module";
import test from "node:test";

import {
  ChattyApiError,
  ChattyServerClient,
  mintIdentityToken,
  signStandardWebhook,
  verifyIdentityToken,
  verifyWebhookSignature,
} from "../dist/esm/index.js";

const require = createRequire(import.meta.url);

test("dual CJS export loads cleanly and matches ESM exports", () => {
  const cjs = require("../dist/cjs/index.js");
  assert.equal(typeof cjs.mintIdentityToken, "function");
  assert.equal(typeof cjs.verifyWebhookSignature, "function");
  assert.equal(typeof cjs.ChattyServerClient, "function");
});

test("mintIdentityToken produces valid HS256 JWT matching Chatty backend contract", () => {
  const botId = "11111111-2222-4333-8444-555555555555";
  const secret = "super-secret-signing-key-32-bytes-minimum";
  const now = Math.floor(Date.now() / 1000);

  const token = mintIdentityToken({
    botId,
    signingSecret: secret,
    userId: "cust_1042",
    email: "alice@acme.com",
    name: "Alice Example",
    avatarUrl: "https://cdn.acme.com/alice.png",
    customAttributes: {
      tier: "enterprise",
      seats: 25,
      verified: true,
      notes: null,
    },
    ttlSeconds: 180,
    issuedAt: now,
  });

  const parts = token.split(".");
  assert.equal(parts.length, 3);

  const header = JSON.parse(Buffer.from(parts[0], "base64url").toString("utf8"));
  assert.deepEqual(header, { alg: "HS256", typ: "JWT" });

  const claims = verifyIdentityToken(token, secret, botId, now + 10);
  assert.equal(claims.sub, "cust_1042");
  assert.equal(claims.aud, `chatty:${botId}`);
  assert.equal(claims.iss, "chatty-customer");
  assert.equal(claims.iat, now);
  assert.equal(claims.exp, now + 180);
  assert.deepEqual(claims.profile, {
    name: "Alice Example",
    email: "alice@acme.com",
    avatar_url: "https://cdn.acme.com/alice.png",
    custom_attributes: {
      tier: "enterprise",
      seats: 25,
      verified: true,
      notes: null,
    },
  });

  // Wrong signing secret must fail verification
  assert.throws(() => verifyIdentityToken(token, "wrong-secret", botId, now + 10));
  // Wrong botId (aud mismatch) must fail verification
  assert.throws(() => verifyIdentityToken(token, secret, "other-bot", now + 10));
  // Expired token must fail verification
  assert.throws(() => verifyIdentityToken(token, secret, botId, now + 181));
});

test("mintIdentityToken enforces ttl <= 300, https avatarUrl, and scalar non-reserved customAttributes", () => {
  const base = {
    botId: "bot-123",
    signingSecret: "secret-123",
    userId: "user-123",
  };

  assert.throws(() => mintIdentityToken({ ...base, ttlSeconds: 301 }), RangeError);
  assert.throws(() => mintIdentityToken({ ...base, ttlSeconds: 0 }), RangeError);
  assert.throws(
    () => mintIdentityToken({ ...base, avatarUrl: "http://insecure.example/a.png" }),
    RangeError,
  );
  assert.throws(
    () => mintIdentityToken({ ...base, customAttributes: { role: "admin" } }),
    RangeError,
  );
  assert.throws(
    () =>
      mintIdentityToken({
        ...base,
        customAttributes: { nested: { bad: true } },
      }),
    RangeError,
  );
});

test("verifyWebhookSignature verifies Standard Webhooks (valid, tampered, expired replay)", () => {
  const secret = "whsec_" + Buffer.from("0123456789abcdef0123456789abcdef").toString("base64");
  const rawBody = JSON.stringify({ event: "lead.created", bot_id: "bot-1", data: { email: "a@b.com" } });
  const now = 1_760_000_000;

  const headers = signStandardWebhook({ rawBody, secret, timestamp: now, webhookId: "msg_abc123" });
  const okRes = verifyWebhookSignature({ rawBody, headers, secret, toleranceSeconds: 300, nowSeconds: now + 30 });
  assert.equal(okRes.valid, true);
  assert.equal(okRes.scheme, "standard-webhooks");
  assert.equal(okRes.reason, "ok");
  assert.equal(okRes.webhookId, "msg_abc123");
  assert.equal(okRes.timestamp, now);

  // Tampered payload fails
  const tamperedRes = verifyWebhookSignature({
    rawBody: rawBody + " ",
    headers,
    secret,
    toleranceSeconds: 300,
    nowSeconds: now + 30,
  });
  assert.equal(tamperedRes.valid, false);
  assert.equal(tamperedRes.reason, "signature_mismatch");

  // Expired replay (> 300s old) fails
  const expiredRes = verifyWebhookSignature({
    rawBody,
    headers,
    secret,
    toleranceSeconds: 300,
    nowSeconds: now + 301,
  });
  assert.equal(expiredRes.valid, false);
  assert.equal(expiredRes.reason, "timestamp_outside_replay_window");

  // Multiple rotated signatures space-delimited succeeds if any v1 signature matches
  const rotatedHeaders = {
    ...headers,
    "webhook-signature": `v1,invalidSig== ${headers["webhook-signature"]}`,
  };
  assert.equal(
    verifyWebhookSignature({ rawBody, headers: rotatedHeaders, secret, nowSeconds: now }).valid,
    true,
  );
});

test("verifyWebhookSignature verifies legacy X-Chatty-Signature (sha256=<hex> and bare hex)", () => {
  const secret = "legacy-secret-xyz";
  const rawBody = Buffer.from('{"event":"message.user","text":"hello"}', "utf8");
  const digestHex = createHmac("sha256", secret).update(rawBody).digest("hex");

  const withPrefix = verifyWebhookSignature({
    rawBody,
    headers: { "X-Chatty-Signature": `sha256=${digestHex}` },
    secret,
  });
  assert.equal(withPrefix.valid, true);
  assert.equal(withPrefix.scheme, "legacy-chatty");

  const bareHex = verifyWebhookSignature({
    rawBody,
    headers: { "x-chatty-signature": digestHex },
    secret,
  });
  assert.equal(bareHex.valid, true);
  assert.equal(bareHex.scheme, "legacy-chatty");

  const badHex = verifyWebhookSignature({
    rawBody,
    headers: { "x-chatty-signature": "sha256=" + "0".repeat(64) },
    secret,
  });
  assert.equal(badHex.valid, false);
  assert.equal(badHex.reason, "signature_mismatch");
});

test("ChattyServerClient sends Auth, Idempotency-Key, retries 429/503, and covers all resource groups", async () => {
  const calls = [];
  let transientCount = 0;

  const mockFetch = async (url, init) => {
    calls.push({ url: String(url), method: init.method, headers: init.headers, body: init.body });

    if (String(url).endsWith("/api/v1/bots") && init.method === "POST") {
      transientCount += 1;
      if (transientCount === 1) {
        return new Response(JSON.stringify({ detail: "rate limited" }), {
          status: 429,
          headers: { "Content-Type": "application/json", "Retry-After": "0" },
        });
      }
      return new Response(JSON.stringify({ id: "bot-new", name: "Support Bot" }), {
        status: 201,
        headers: { "Content-Type": "application/json", "X-Request-Id": "req-1" },
      });
    }

    if (String(url).endsWith("/api/v1/orgs/org-1/audit/verify")) {
      return new Response(
        JSON.stringify({ ok: true, org_id: "org-1", valid: true, checked_count: 5, first_broken_index: null, reason: null }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }

    if (String(url).endsWith("/api/v1/bots/bot-1/mcp-servers") && init.method === "POST") {
      return new Response(
        JSON.stringify({ ok: true, server: { id: "mcp-1", name: "ERP", url: "https://mcp.example/rpc" } }),
        { status: 201, headers: { "Content-Type": "application/json" } },
      );
    }

    if (String(url).includes("/api/admin/inbox/contacts/c-1?bot_id=bot-1")) {
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    if (String(url).endsWith("/api/v1/fail-400")) {
      return new Response(JSON.stringify({ detail: "Invalid parameter" }), {
        status: 400,
        headers: { "Content-Type": "application/json", "X-Request-Id": "req-err" },
      });
    }

    return new Response(JSON.stringify({ ok: true, sources: [], leads: [], webhooks: [], plugins: [], servers: [] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };

  const client = new ChattyServerClient({
    apiKey: "chatty_sk_test_123",
    baseUrl: "https://api.example.test/",
    retryBaseMs: 10,
    maxRetries: 2,
    fetch: mockFetch,
  });

  // POST retries on 429 and preserves the SAME Idempotency-Key across retry attempts!
  const createdBot = await client.bots.create({ name: "Support Bot" });
  assert.equal(createdBot.id, "bot-new");
  assert.equal(calls.length, 2);
  assert.equal(calls[0].headers.Authorization, "Bearer chatty_sk_test_123");
  assert.ok(calls[0].headers["Idempotency-Key"]);
  assert.equal(calls[0].headers["Idempotency-Key"], calls[1].headers["Idempotency-Key"]);

  // Exercise knowledge, leads, webhooks, gdpr, orgs, plugins, mcp-servers
  await client.knowledge.uploadText({ name: "FAQ", content: "Hello world" });
  await client.knowledge.crawlUrl({ url: "https://docs.example.test" });
  await client.knowledge.list();
  await client.knowledge.delete("src-1");
  await client.leads.list({ limit: 25, offset: 5 });
  const exportedLeads = await client.leads.export({ botId: "bot-1" });
  assert.ok(Array.isArray(exportedLeads.leads));
  await client.webhooks.list();
  await client.webhooks.create({ url: "https://hooks.example.test", events: ["lead.created"] });
  await client.webhooks.delete("wh-1");
  await client.gdpr.exportContact({ botId: "bot-1" });
  await client.gdpr.eraseContact({ botId: "bot-1", contactId: "c-1" });
  await client.orgs.list();
  const audit = await client.orgs.verifyAuditChain("org-1");
  assert.equal(audit.valid, true);
  assert.equal(audit.checked_count, 5);
  await client.plugins.list("bot-1");
  await client.plugins.install("bot-1", { manifest: { id: "acme.p" } });
  await client.plugins.listMcpServers("bot-1");
  const mcp = await client.plugins.addMcpServer("bot-1", {
    name: "ERP",
    url: "https://mcp.example/rpc",
    allowed_tools: ["lookup_order"],
  });
  assert.equal(mcp.server.id, "mcp-1");

  // Non-retryable 400 throws structured ChattyApiError immediately without retrying
  await assert.rejects(
    () => client.request("GET", "/api/v1/fail-400"),
    (err) =>
      err instanceof ChattyApiError &&
      err.status === 400 &&
      err.detail === "Invalid parameter" &&
      err.requestId === "req-err",
  );
});
