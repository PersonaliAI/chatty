import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHmac } from "node:crypto";
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const CLI_DIR = dirname(dirname(fileURLToPath(import.meta.url)));
const BIN_PATH = join(CLI_DIR, "bin", "chatty.mjs");
const REPO_ROOT = resolve(CLI_DIR, "..", "..");
const TEMPLATES_DIR = join(REPO_ROOT, "templates");

function runBin(args, env = {}) {
  return new Promise((resolvePromise) => {
    execFile(
      process.execPath,
      [BIN_PATH, ...args],
      {
        encoding: "utf8",
        env: { ...process.env, ...env },
      },
      (err, stdout, stderr) => {
        resolvePromise({
          code: err ? (typeof err.code === "number" ? err.code : 1) : 0,
          stdout: String(stdout || ""),
          stderr: String(stderr || ""),
        });
      },
    );
  });
}

test("chatty template validate succeeds on EVERY real templates/*.json file in the repository", async () => {
  const files = readdirSync(TEMPLATES_DIR).filter((f) => f.endsWith(".json"));
  assert.ok(files.length >= 5, `Expected >= 5 starter templates, found ${files.length}`);

  for (const file of files) {
    const res = await runBin(["template", "validate", join(TEMPLATES_DIR, file), "--json"]);
    assert.equal(res.code, 0, `Template ${file} failed validation: ${res.stdout} ${res.stderr}`);
    const parsed = JSON.parse(res.stdout);
    assert.equal(parsed.valid, true);
    assert.deepEqual(parsed.errors, []);
  }
});

test("chatty template validate rejects invalid template JSON with exit code 1", async () => {
  const dir = mkdtempSync(join(tmpdir(), "chatty-cli-tpl-"));
  try {
    const badFile = join(dir, "bad-template.json");
    writeFileSync(
      badFile,
      JSON.stringify({ schema_version: "2.0", id: "BAD ID!", bot: { name: "" } }),
      "utf8",
    );
    const res = await runBin(["template", "validate", badFile, "--json"]);
    assert.equal(res.code, 1);
    const parsed = JSON.parse(res.stdout);
    assert.equal(parsed.valid, false);
    assert.ok(parsed.errors.length >= 3);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("chatty plugin validate accepts valid chatty-plugin.json and rejects HTTP/bad-semver/unknown-scope", async () => {
  const dir = mkdtempSync(join(tmpdir(), "chatty-cli-plugin-"));
  try {
    const validManifest = {
      schema_version: "1.0",
      id: "acme.guard",
      version: "1.0.0",
      name: "Acme Guard",
      runtime: "http_webhook",
      endpoint_url: "https://plugins.acme.example/chatty",
      scopes: ["messages:read", "messages:write"],
      hooks: [
        {
          event: "before_outgoing_message",
          path: "/hooks/redact",
          timeout_ms: 2000,
          failure_policy: "fail_open",
        },
      ],
    };
    const validPath = join(dir, "chatty-plugin.json");
    writeFileSync(validPath, JSON.stringify(validManifest, null, 2), "utf8");

    const ok = await runBin(["plugin", "validate", validPath, "--json"]);
    assert.equal(ok.code, 0, ok.stderr);
    assert.equal(JSON.parse(ok.stdout).valid, true);

    const badPath = join(dir, "bad-plugin.json");
    writeFileSync(
      badPath,
      JSON.stringify({
        ...validManifest,
        version: "v1.0",
        endpoint_url: "http://insecure.example/chatty",
        scopes: ["root:all"],
        hooks: [{ event: "invalid_event" }],
      }),
      "utf8",
    );
    const bad = await runBin(["plugin", "validate", badPath, "--json"]);
    assert.equal(bad.code, 1);
    const badParsed = JSON.parse(bad.stdout);
    assert.equal(badParsed.valid, false);
    assert.ok(badParsed.errors.length >= 4);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("chatty identity mint and inspect produce valid HS256 JWTs with exact Chatty claims", async () => {
  const botId = "11111111-2222-4333-8444-555555555555";
  const secret = "cli-identity-secret-32-bytes-key";

  const minted = await runBin([
    "identity",
    "mint",
    "--bot-id",
    botId,
    "--secret",
    secret,
    "--user-id",
    "usr_77",
    "--email",
    "dev@acme.com",
    "--name",
    "Dev User",
    "--attr",
    "plan=enterprise",
    "--attr",
    "seats=42",
    "--attr",
    "vip=true",
    "--ttl",
    "120",
    "--json",
  ]);
  assert.equal(minted.code, 0, minted.stderr);
  const out = JSON.parse(minted.stdout);
  assert.equal(out.header.alg, "HS256");
  assert.equal(out.claims.sub, "usr_77");
  assert.equal(out.claims.aud, `chatty:${botId}`);
  assert.equal(out.claims.iss, "chatty-customer");
  assert.equal(out.claims.exp - out.claims.iat, 120);
  assert.deepEqual(out.claims.profile.custom_attributes, {
    plan: "enterprise",
    seats: 42,
    vip: true,
  });

  // Inspect command decodes the token cleanly
  const inspected = await runBin(["identity", "inspect", out.token]);
  assert.equal(inspected.code, 0, inspected.stderr);
  assert.equal(JSON.parse(inspected.stdout).claims.sub, "usr_77");
});

test("chatty webhook verify supports Standard Webhooks and legacy X-Chatty-Signature", async () => {
  const secret = "whsec_" + Buffer.from("0123456789abcdef0123456789abcdef").toString("base64");
  const payload = '{"event":"lead.created","bot_id":"bot-1"}';
  const msgId = "msg_cli_1";
  const ts = 1_760_000_000;
  const keyBytes = Buffer.from("0123456789abcdef0123456789abcdef");
  const sigB64 = createHmac("sha256", keyBytes)
    .update(`${msgId}.${ts}.${payload}`, "utf8")
    .digest("base64");

  const okStd = await runBin([
    "webhook",
    "verify",
    "--secret",
    secret,
    "--webhook-id",
    msgId,
    "--timestamp",
    String(ts),
    "--now",
    String(ts + 10),
    "--signature",
    `v1,${sigB64}`,
    "--payload",
    payload,
    "--json",
  ]);
  assert.equal(okStd.code, 0, okStd.stderr);
  assert.equal(JSON.parse(okStd.stdout).valid, true);
  assert.equal(JSON.parse(okStd.stdout).scheme, "standard-webhooks");

  // Expired replay fails with exit code 1
  const expiredStd = await runBin([
    "webhook",
    "verify",
    "--secret",
    secret,
    "--webhook-id",
    msgId,
    "--timestamp",
    String(ts),
    "--now",
    String(ts + 301),
    "--signature",
    `v1,${sigB64}`,
    "--payload",
    payload,
    "--json",
  ]);
  assert.equal(expiredStd.code, 1);
  assert.equal(JSON.parse(expiredStd.stdout).reason, "timestamp_outside_replay_window");

  // Legacy sha256=<hex>
  const legacySecret = "legacy-cli-secret";
  const hex = createHmac("sha256", legacySecret).update(payload, "utf8").digest("hex");
  const okLegacy = await runBin([
    "webhook",
    "verify",
    "--secret",
    legacySecret,
    "--signature",
    `sha256=${hex}`,
    "--payload",
    payload,
    "--json",
  ]);
  assert.equal(okLegacy.code, 0, okLegacy.stderr);
  assert.equal(JSON.parse(okLegacy.stdout).scheme, "legacy-chatty");
});

test("chatty bot pull and chatty bot push round-trip config-as-code against mock API server", async () => {
  const received = [];
  const server = createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const bodyStr = Buffer.concat(chunks).toString("utf8");
      received.push({ method: req.method, url: req.url, headers: req.headers, body: bodyStr });
      res.setHeader("Content-Type", "application/json");
      if (req.method === "GET" && req.url === "/api/v1/bots/bot-42") {
        res.end(
          JSON.stringify({
            id: "bot-42",
            name: "Support Bot",
            welcome_message: "Hi there!",
            primary_color: "#4338CA",
            strict_mode: true,
          }),
        );
        return;
      }
      if (req.method === "PATCH" && req.url === "/api/v1/bots/bot-42") {
        const parsed = JSON.parse(bodyStr);
        res.end(JSON.stringify({ id: "bot-42", ...parsed }));
        return;
      }
      res.statusCode = 404;
      res.end(JSON.stringify({ detail: "Not found" }));
    });
  });

  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  const dir = mkdtempSync(join(tmpdir(), "chatty-cli-bot-"));

  try {
    const outPath = join(dir, "bot.json");
    const pullRes = await runBin(
      ["bot", "pull", "bot-42", "--out", outPath, "--base-url", baseUrl, "--json"],
      { CHATTY_API_KEY: "chatty_sk_cli_test" },
    );
    assert.equal(pullRes.code, 0, pullRes.stderr);
    const pulled = JSON.parse(readFileSync(outPath, "utf8"));
    assert.equal(pulled.bot_id, "bot-42");
    assert.equal(pulled.bot.name, "Support Bot");

    // Mutate pulled config-as-code file and push it back
    pulled.bot.name = "Support Bot v2";
    writeFileSync(outPath, JSON.stringify(pulled, null, 2), "utf8");

    const pushRes = await runBin(
      ["bot", "push", outPath, "--base-url", baseUrl, "--json"],
      { CHATTY_API_KEY: "chatty_sk_cli_test" },
    );
    assert.equal(pushRes.code, 0, pushRes.stderr);
    const pushed = JSON.parse(pushRes.stdout);
    assert.equal(pushed.action, "updated");
    assert.equal(pushed.bot.name, "Support Bot v2");

    const patchCall = received.find((c) => c.method === "PATCH");
    assert.ok(patchCall);
    assert.equal(patchCall.headers.authorization, "Bearer chatty_sk_cli_test");
    assert.ok(patchCall.headers["idempotency-key"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
    await new Promise((r) => server.close(r));
  }
});

test("boolean flag --create before positional file path does NOT swallow bot.json", async () => {
  const received = [];
  const server = createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const bodyStr = Buffer.concat(chunks).toString("utf8");
      received.push({ method: req.method, url: req.url, headers: req.headers, body: bodyStr });
      res.setHeader("Content-Type", "application/json");
      if (req.method === "POST" && req.url === "/api/v1/bots") {
        const parsed = JSON.parse(bodyStr);
        res.statusCode = 201;
        res.end(JSON.stringify({ id: "bot-created-1", ...parsed }));
        return;
      }
      res.statusCode = 404;
      res.end(JSON.stringify({ detail: "Not found" }));
    });
  });

  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  const dir = mkdtempSync(join(tmpdir(), "chatty-cli-create-"));

  try {
    const botFile = join(dir, "bot.json");
    writeFileSync(
      botFile,
      JSON.stringify({ bot_id: "existing-id", bot: { name: "New Created Bot", strict_mode: true } }),
      "utf8",
    );

    const res = await runBin(
      ["bot", "push", "--create", botFile, "--base-url", baseUrl, "--json"],
      { CHATTY_API_KEY: "chatty_oat_test_token" },
    );
    assert.equal(res.code, 0, res.stderr);
    const parsed = JSON.parse(res.stdout);
    assert.equal(parsed.action, "created");
    assert.equal(parsed.bot.id, "bot-created-1");
    assert.equal(parsed.bot.name, "New Created Bot");
    assert.equal(received.length, 1);
    assert.equal(received[0].method, "POST");
    assert.equal(received[0].url, "/api/v1/bots");
    assert.equal(received[0].headers.authorization, "Bearer chatty_oat_test_token");
  } finally {
    rmSync(dir, { recursive: true, force: true });
    await new Promise((r) => server.close(r));
  }
});

test("valueless value flags are rejected cleanly instead of coercing boolean true", async () => {
  const missingOut = await runBin(["bot", "pull", "bot-42", "--out"]);
  assert.equal(missingOut.code, 1);
  assert.match(missingOut.stderr, /--out requires a value/i);

  const missingBotId = await runBin([
    "identity",
    "mint",
    "--bot-id",
    "--user-id",
    "usr_1",
  ]);
  assert.equal(missingBotId.code, 1);
  assert.match(missingBotId.stderr, /--bot-id requires a value/i);

  const missingSecret = await runBin([
    "webhook",
    "verify",
    "--secret",
    "--payload",
    "{}",
    "--signature",
    "sha256=00",
  ]);
  assert.equal(missingSecret.code, 1);
  assert.match(missingSecret.stderr, /--secret requires a value/i);
});

test("identity mint and webhook verify load secrets from CHATTY_SIGNING_SECRET and CHATTY_WEBHOOK_SECRET env vars", async () => {
  const botId = "11111111-2222-4333-8444-555555555555";
  const signingSecret = "env-signing-secret-never-in-argv";

  const minted = await runBin(
    ["identity", "mint", "--bot-id", botId, "--user-id", "usr_env", "--json"],
    { CHATTY_SIGNING_SECRET: signingSecret },
  );
  assert.equal(minted.code, 0, minted.stderr);
  const mintedOut = JSON.parse(minted.stdout);
  assert.equal(mintedOut.claims.sub, "usr_env");
  assert.equal(mintedOut.claims.aud, `chatty:${botId}`);

  const webhookSecret = "whsec_" + Buffer.from("fedcba9876543210fedcba9876543210").toString("base64");
  const payload = '{"event":"lead.created","bot_id":"bot-env"}';
  const msgId = "msg_env_1";
  const ts = 1_760_000_000;
  const sigB64 = createHmac("sha256", Buffer.from("fedcba9876543210fedcba9876543210"))
    .update(`${msgId}.${ts}.${payload}`, "utf8")
    .digest("base64");

  const verified = await runBin(
    [
      "webhook",
      "verify",
      "--webhook-id",
      msgId,
      "--timestamp",
      String(ts),
      "--now",
      String(ts + 5),
      "--signature",
      `v1,${sigB64}`,
      "--payload",
      payload,
      "--json",
    ],
    { CHATTY_WEBHOOK_SECRET: webhookSecret },
  );
  assert.equal(verified.code, 0, verified.stderr);
  const verifiedOut = JSON.parse(verified.stdout);
  assert.equal(verifiedOut.valid, true);
  assert.equal(verifiedOut.scheme, "standard-webhooks");
});
