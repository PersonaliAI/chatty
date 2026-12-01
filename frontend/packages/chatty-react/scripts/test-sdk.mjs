import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const pkgDir = path.resolve(scriptsDir, "..");
const distDir = path.join(pkgDir, "dist");
const distUrl = (file) => pathToFileURL(path.join(distDir, file)).href;

function createSseStream(chunks) {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

test("ChattyApiClient parses canonical SSE token/done events split across chunks", async () => {
  const { ChattyApiClient } = await import(distUrl("chat.js"));
  const requests = [];
  const mockFetch = async (url, init) => {
    requests.push({ url: String(url), init });
    return new Response(
      createSseStream([
        'data: {"type":"token","text":"Hel',
        'lo "}\n\ndata: {"type":"token","text":"world!"}\n\n',
        'data: {"type":"done","reply":"Hello world!","sources":[{"name":"Help Docs","type":"url","url":"https://docs.example.com"}]}\n\n',
      ]),
      {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      }
    );
  };

  const client = new ChattyApiClient({
    botId: "bot-123",
    apiUrl: "https://api.test.example/",
    widgetToken: "wt-abc",
    fetch: mockFetch,
  });

  const receivedTokens = [];
  const result = await client.sendMessageStream(
    { sessionId: "sess-1", text: "Hi there" },
    {
      onToken: (tok) => receivedTokens.push(tok),
    }
  );

  assert.deepEqual(receivedTokens, ["Hello ", "world!"]);
  assert.equal(result.reply, "Hello world!");
  assert.equal(result.sources.length, 1);
  assert.equal(result.sources[0].name, "Help Docs");
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "https://api.test.example/api/widget/chat/stream");
  assert.equal(requests[0].init.headers["X-Widget-Token"], "wt-abc");
});

test("ChattyApiClient identify sets X-Chatty-Visitor header and logout revokes & clears it", async () => {
  const { ChattyApiClient } = await import(distUrl("chat.js"));
  const calls = [];
  const mockFetch = async (url, init) => {
    const u = String(url);
    calls.push({ url: u, headers: init?.headers || {}, body: init?.body ? JSON.parse(init.body) : null });
    if (u.endsWith("/api/widget/identity")) {
      return Response.json({
        visitor_token: "vtok_" + "x".repeat(38),
        session_id: "ci-11111111-1111-4111-8111-111111111111",
        expires_at: "2099-01-01T00:00:00Z",
      });
    }
    if (u.endsWith("/api/widget/chat")) {
      return Response.json({ reply: "Authenticated reply", session_id: "ci-11111111-1111-4111-8111-111111111111" });
    }
    if (u.endsWith("/api/widget/identity/logout")) {
      return Response.json({ ok: true });
    }
    return Response.json({ messages: [] });
  };

  const client = new ChattyApiClient({
    botId: "bot-456",
    apiUrl: "https://api.test.example",
    fetch: mockFetch,
  });

  const identity = await client.identify("signed-jwt-token");
  assert.equal(identity.session_id, "ci-11111111-1111-4111-8111-111111111111");
  assert.equal(calls[0].body.identity_token, "signed-jwt-token");

  await client.sendMessage({ sessionId: identity.session_id, text: "Check my order" });
  assert.equal(calls[1].headers["X-Chatty-Visitor"], identity.visitor_token);

  await client.logout();
  assert.equal(calls[2].url, "https://api.test.example/api/widget/identity/logout");
  assert.equal(calls[2].headers["X-Chatty-Visitor"], identity.visitor_token);
  assert.equal(client.getVisitorToken(), undefined);

  await client.poll("anon-session", "2026-01-01T00:00:00Z");
  assert.equal(calls[3].headers["X-Chatty-Visitor"], undefined);
});

test("ChattyApiClient createVoiceToken and registerPushToken match backend wire contract", async () => {
  const { ChattyApiClient, ChattyRateLimitError } = await import(distUrl("chat.js"));
  const calls = [];
  const mockFetch = async (url, init) => {
    const u = String(url);
    calls.push({ url: u, headers: init?.headers || {}, body: JSON.parse(init.body) });
    if (u.endsWith("/api/widget/voice/token")) {
      return Response.json({
        serverUrl: "wss://livekit.test.example",
        participantToken: "lk-jwt-123",
        roomName: "room-1",
        participantName: "Alice",
      });
    }
    if (u.endsWith("/api/widget/notifications/register")) {
      return Response.json({ registered: true, id: "push-sub-1" });
    }
    return new Response(JSON.stringify({ detail: "Too many requests" }), { status: 429 });
  };

  const client = new ChattyApiClient({
    botId: "bot-voice",
    apiUrl: "https://api.test.example",
    widgetToken: "wt-voice",
    visitorToken: "vtok-voice",
    fetch: mockFetch,
  });

  const voice = await client.createVoiceToken({
    sessionId: "sess-v1",
    participantName: "Alice",
    voiceLanguage: "en-US",
  });
  assert.equal(voice.serverUrl, "wss://livekit.test.example");
  assert.equal(voice.participantToken, "lk-jwt-123");
  assert.equal(calls[0].headers["X-Widget-Token"], "wt-voice");
  assert.equal(calls[0].headers["X-Chatty-Visitor"], "vtok-voice");
  assert.equal(calls[0].body.bot_id, "bot-voice");
  assert.equal(calls[0].body.session_id, "sess-v1");
  assert.equal(calls[0].body.voice_language, "en-US");

  const push = await client.registerPushToken({
    sessionId: "sess-v1",
    subscriptionId: "onesignal-sub-999",
    platform: "web",
    metadata: { locale: "en-US" },
  });
  assert.deepEqual(push, { registered: true, id: "push-sub-1" });
  assert.equal(calls[1].url, "https://api.test.example/api/widget/notifications/register");
  assert.equal(calls[1].body.subscription_id, "onesignal-sub-999");
  assert.equal(calls[1].body.platform, "web");

  await assert.rejects(
    client.sendMessage({ sessionId: "sess-v1", text: "rate limited" }),
    (err) => err instanceof ChattyRateLimitError && err.status === 429
  );
});

test("Card URL & payment provider helpers reject unsafe schemes and spoofed gateways", async () => {
  const cards = await import(distUrl("cards.js"));
  assert.equal(typeof cards.ProductCard, "function");
  assert.equal(typeof cards.VideoCard, "function");
  assert.equal(typeof cards.CheckoutCard, "function");
  assert.equal(typeof cards.OrderCard, "function");

  assert.equal(cards.isSafeHttpUrl("https://shop.example.com/p/1"), true);
  assert.equal(cards.isSafeHttpUrl("javascript:alert(1)"), false);
  assert.equal(cards.isSafeHttpUrl("data:text/html,<script>alert(1)</script>"), false);
  assert.equal(cards.isSafeHttpUrl("//evil.com/phish"), false);
  assert.equal(cards.getSafeHref("  https://cdn.example.com/a.jpg  "), "https://cdn.example.com/a.jpg");
  assert.equal(cards.getSafeHref("vbscript:msgbox(1)"), null);

  assert.equal(cards.getVerifiedPaymentProvider("https://checkout.stripe.com/c/pay/cs_test"), "stripe");
  assert.equal(cards.getVerifiedPaymentProvider("https://checkout.polar.sh/abc"), "polar");
  assert.equal(cards.getVerifiedPaymentProvider("https://store.lemonsqueezy.com/checkout/buy/1"), "lemonsqueezy");
  assert.equal(cards.getVerifiedPaymentProvider("https://www.paypal.com/checkoutnow"), "paypal");
  assert.equal(cards.getVerifiedPaymentProvider("http://checkout.stripe.com/insecure"), null);
  assert.equal(cards.getVerifiedPaymentProvider("https://checkout.stripe.com.evil.com/pay"), null);
});

test("Root package entrypoint is lightweight and free of LiveKit and InlineBookingCard", async () => {
  const rootMod = await import(distUrl("index.js"));
  assert.equal(typeof rootMod.ChattyWidget, "function");
  assert.equal(typeof rootMod.ChatWidget, "function");
  assert.equal(typeof rootMod.useChatty, "function");
  assert.equal(rootMod.default, rootMod.ChattyWidget);

  const rootSource = fs.readFileSync(path.join(distDir, "index.js"), "utf8");
  assert.equal(rootSource.startsWith('"use client";'), true, 'Root dist/index.js should preserve "use client" directive');
  assert.equal(rootSource.includes("@livekit/components-react"), false);
  assert.equal(rootSource.includes("livekit-client"), false);
  assert.equal(rootSource.includes("InlineBookingCard"), false);
  assert.ok(Buffer.byteLength(rootSource, "utf8") < 16384, "Root index.js should stay under 16 KB");

  assert.equal(fs.existsSync(path.join(distDir, "voice.js")), true);
  assert.equal(fs.existsSync(path.join(distDir, "chat.js")), true);
  assert.equal(fs.existsSync(path.join(distDir, "cards.js")), true);
  assert.equal(fs.existsSync(path.join(distDir, "styles.css")), true);
  assert.equal(fs.existsSync(path.join(distDir, "index.d.ts")), true);
  assert.equal(fs.existsSync(path.join(distDir, "chat.d.ts")), true);
  assert.equal(fs.existsSync(path.join(distDir, "voice.d.ts")), true);
  assert.equal(fs.existsSync(path.join(distDir, "cards.d.ts")), true);

  // Standalone IIFE bundle & KaTeX font bloat must NEVER leak into npm dist/
  const distFiles = fs.readdirSync(distDir);
  assert.equal(
    distFiles.some((f) => f.startsWith("chatty-app")),
    false,
    "Standalone chatty-app bundle must not be emitted into npm dist/"
  );
  assert.equal(
    distFiles.some((f) => f.startsWith("KaTeX_")),
    false,
    "KaTeX font files must not bloat npm dist/"
  );
});

test("ChattyApiClient sendMessageStream handles delta frames, trailing paused after done, and throws ChattyStreamError on error", async () => {
  const { ChattyApiClient, ChattyStreamError } = await import(distUrl("chat.js"));

  // 1. delta + token + done + trailing paused frame (no early abort before paused!)
  let pausedCalled = false;
  const mockFetch = async () =>
    new Response(
      createSseStream([
        'data: {"type":"token","text":"Handing "}\n\n',
        'data: {"type":"delta","text":"you over"}\n\n',
        'data: {"type":"done","reply":"Handing you over","sources":[]}\n\n',
        'data: {"type":"token","text":"ignored-after-done"}\n\n',
        'data: {"type":"paused"}',
      ]),
      {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      }
    );

  const client = new ChattyApiClient({
    botId: "bot-sse",
    apiUrl: "https://api.test.example",
    fetch: mockFetch,
  });

  const tokens = [];
  const res = await client.sendMessageStream(
    { sessionId: "ci-1", text: "Talk to a human" },
    {
      onToken: (tok) => tokens.push(tok),
      onPaused: () => {
        pausedCalled = true;
      },
    }
  );
  assert.deepEqual(tokens, ["Handing ", "you over"]);
  assert.equal(res.reply, "Handing you over");
  assert.equal(res.aiPaused, true);
  assert.equal(pausedCalled, true);

  // 2. Mid-stream {"type":"error"} throws ChattyStreamError (distinct from transport errors)
  const errClient = new ChattyApiClient({
    botId: "bot-sse",
    apiUrl: "https://api.test.example",
    fetch: async () =>
      new Response(
        createSseStream(['data: {"type":"error","detail":"Upstream LLM interrupted"}\n\n']),
        { status: 200, headers: { "Content-Type": "text/event-stream" } }
      ),
  });

  await assert.rejects(
    errClient.sendMessageStream({ sessionId: "ci-1", text: "Hello" }),
    (err) => err instanceof ChattyStreamError && err.detail === "Upstream LLM interrupted"
  );
});

test("ChattyApiClient ensureIdentity bootstraps anonymous ci- session and persists visitorToken", async () => {
  const { ChattyApiClient } = await import(distUrl("chat.js"));
  const calls = [];
  const client = new ChattyApiClient({
    botId: "bot-anon",
    apiUrl: "https://api.test.example",
    fetch: async (url, init) => {
      calls.push({ url: String(url), headers: init?.headers || {}, body: init?.body ? JSON.parse(init.body) : null });
      return Response.json({
        visitor_token: "vtok_anon_123",
        session_id: "ci-anon-1",
        expires_at: "2099-01-01T00:00:00Z",
      });
    },
  });

  const identity = await client.ensureIdentity();
  assert.equal(identity.session_id, "ci-anon-1");
  assert.equal(identity.visitor_token, "vtok_anon_123");
  assert.equal(client.getVisitorToken(), "vtok_anon_123");
  assert.equal(client.getSessionId(), "ci-anon-1");
  assert.equal(calls[0].body.bot_id, "bot-anon");
  assert.equal(calls[0].body.identity_token, undefined);

  await client.ensureIdentity(undefined, { newConversation: true });
  assert.equal(calls[1].body.new_conversation, true);
  assert.equal(calls[1].headers["X-Chatty-Visitor"], "vtok_anon_123");
});
