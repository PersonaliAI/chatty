import { randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { decodeJwt, mintIdentityToken, verifyWebhook } from "./crypto.mjs";
import { validatePluginManifest, validateTemplate } from "./validators.mjs";

export const CLI_VERSION = "1.0.0";
const DEFAULT_BASE_URL = "https://api.chatty.personaliai.com";

const BOT_PUSH_FIELDS = [
  "name",
  "welcome_message",
  "system_instructions",
  "selected_model",
  "primary_color",
  "widget_style",
  "response_language",
  "strict_mode",
  "lead_capture_enabled",
  "avatar_url",
  "avatar_icon",
  "logo_url",
  "teaser_message",
  "conversation_starters",
  "custom_css",
  "hide_branding",
  "allowed_domains",
  "max_daily_meetings",
  "max_weekly_meetings",
];

const BOOLEAN_FLAGS = new Set(["create", "json", "help", "h", "version", "v"]);
const FETCH_TIMEOUT_MS = 30_000;

function parseArgs(argv) {
  const positionals = [];
  const flags = {};
  const multiFlags = {};

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--") {
      positionals.push(...argv.slice(i + 1));
      break;
    }
    if (arg.startsWith("--")) {
      const eqIdx = arg.indexOf("=");
      if (eqIdx !== -1) {
        const key = arg.slice(2, eqIdx);
        const val = arg.slice(eqIdx + 1);
        if (BOOLEAN_FLAGS.has(key)) {
          const lower = val.toLowerCase();
          if (lower === "true" || lower === "1") {
            flags[key === "h" ? "help" : key === "v" ? "version" : key] = true;
          } else if (lower === "false" || lower === "0") {
            flags[key === "h" ? "help" : key === "v" ? "version" : key] = false;
          } else {
            throw new Error(`Boolean flag --${key} expects true or false, got "${val}"`);
          }
        } else {
          flags[key] = val;
          (multiFlags[key] ||= []).push(val);
        }
      } else {
        const key = arg.slice(2);
        if (BOOLEAN_FLAGS.has(key)) {
          if (key === "h") flags.help = true;
          else if (key === "v") flags.version = true;
          else flags[key] = true;
        } else {
          const next = argv[i + 1];
          if (next === undefined || next.startsWith("--") || next === "-h" || next === "-v") {
            throw new Error(`Flag --${key} requires a value`);
          }
          flags[key] = next;
          (multiFlags[key] ||= []).push(next);
          i += 1;
        }
      }
    } else if (arg === "-h") {
      flags.help = true;
    } else if (arg === "-v") {
      flags.version = true;
    } else {
      positionals.push(arg);
    }
  }
  return { positionals, flags, multiFlags };
}

function parseScalarAttr(rawVal) {
  if (rawVal === "true") return true;
  if (rawVal === "false") return false;
  if (rawVal === "null") return null;
  if (/^-?\d+(\.\d+)?$/.test(rawVal)) {
    const n = Number(rawVal);
    if (Number.isFinite(n)) return n;
  }
  return rawVal;
}

function readJsonFile(filePath) {
  const abs = resolve(filePath);
  const raw = readFileSync(abs, "utf8");
  return { abs, data: JSON.parse(raw) };
}

function printHelp(out) {
  out.write(
    [
      `chatty-cli v${CLI_VERSION} — Official Developer CLI for the Chatty Enterprise AI platform`,
      "",
      "Usage:",
      "  chatty bot pull <botId> [--out bot.json] [--api-key ...] [--base-url ...]",
      "  chatty bot push <bot.json> [--bot-id <botId>] [--create] [--api-key ...] [--base-url ...]",
      "  chatty template validate <file.json> [--json]",
      "  chatty plugin validate <chatty-plugin.json> [--json]",
      "  chatty identity mint --bot-id <id> [--secret <secret>] --user-id <uid> [--email ...] [--name ...] [--ttl 300] [--attr k=v] [--json]",
      "  chatty identity inspect <jwt> [--json]",
      "  chatty webhook verify [--secret <secret>] --payload <json|@file> --signature <sig> [--webhook-id <id>] [--timestamp <ts>] [--tolerance 300] [--json]",
      "",
      "Environment Variables:",
      "  CHATTY_API_KEY         Default API key (chatty_sk_*) or OAuth token (chatty_oat_*; required for --create)",
      "  CHATTY_BASE_URL        Default API base URL (default: https://api.chatty.personaliai.com)",
      "  CHATTY_SIGNING_SECRET  Default HS256 signing secret for `identity mint` (avoids CLI argv exposure)",
      "  CHATTY_WEBHOOK_SECRET  Default signing secret for `webhook verify` (avoids CLI argv exposure)",
      "",
    ].join("\n"),
  );
}

async function handleBotPull(positionals, flags, io) {
  const botId = positionals[2];
  if (!botId) {
    io.stderr.write("Error: botId is required. Usage: chatty bot pull <botId> --out bot.json\n");
    return 1;
  }
  const apiKey = String(flags["api-key"] || process.env.CHATTY_API_KEY || "").trim();
  if (!apiKey) {
    io.stderr.write("Error: API key required via --api-key or CHATTY_API_KEY\n");
    return 1;
  }
  const baseUrl = String(flags["base-url"] || process.env.CHATTY_BASE_URL || DEFAULT_BASE_URL).replace(
    /\/+$/,
    "",
  );

  const resp = await io.fetch(`${baseUrl}/api/v1/bots/${encodeURIComponent(botId)}`, {
    method: "GET",
    headers: {
      Authorization: `Bearer ${apiKey}`,
      Accept: "application/json",
      "User-Agent": `chatty-cli/${CLI_VERSION}`,
    },
    signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
  });
  const text = await resp.text();
  if (!resp.ok) {
    io.stderr.write(`Error: GET /api/v1/bots/${botId} failed (${resp.status}): ${text}\n`);
    return 1;
  }
  const bot = JSON.parse(text);
  const snapshot = {
    schema_version: "1.0",
    pulled_at: new Date().toISOString(),
    bot_id: bot.id || botId,
    bot,
  };
  const serialized = JSON.stringify(snapshot, null, 2) + "\n";

  if (flags.out && typeof flags.out === "string") {
    const outPath = resolve(flags.out);
    writeFileSync(outPath, serialized, "utf8");
    if (flags.json) {
      io.stdout.write(JSON.stringify({ ok: true, bot_id: snapshot.bot_id, out: outPath }) + "\n");
    } else {
      io.stdout.write(`Pulled bot ${snapshot.bot_id} -> ${outPath}\n`);
    }
  } else {
    io.stdout.write(serialized);
  }
  return 0;
}

async function handleBotPush(positionals, flags, io) {
  const filePath = positionals[2];
  if (!filePath) {
    io.stderr.write("Error: config file is required. Usage: chatty bot push <bot.json>\n");
    return 1;
  }
  const apiKey = String(flags["api-key"] || process.env.CHATTY_API_KEY || "").trim();
  if (!apiKey) {
    io.stderr.write("Error: API key required via --api-key or CHATTY_API_KEY\n");
    return 1;
  }
  const baseUrl = String(flags["base-url"] || process.env.CHATTY_BASE_URL || DEFAULT_BASE_URL).replace(
    /\/+$/,
    "",
  );

  const { data } = readJsonFile(filePath);
  const sourceObj = data && typeof data.bot === "object" && data.bot !== null ? data.bot : data;
  const botId = String(flags["bot-id"] || data.bot_id || sourceObj.id || "").trim();

  const payload = {};
  for (const field of BOT_PUSH_FIELDS) {
    if (sourceObj[field] !== undefined && sourceObj[field] !== null) {
      payload[field] = sourceObj[field];
    }
  }
  if (Object.keys(payload).length === 0) {
    io.stderr.write("Error: no pushable bot configuration fields found in file\n");
    return 1;
  }

  const isCreate = Boolean(flags.create) || !botId;
  const method = isCreate ? "POST" : "PATCH";
  const endpoint = isCreate ? "/api/v1/bots" : `/api/v1/bots/${encodeURIComponent(botId)}`;

  const resp = await io.fetch(`${baseUrl}${endpoint}`, {
    method,
    headers: {
      Authorization: `Bearer ${apiKey}`,
      "Content-Type": "application/json",
      Accept: "application/json",
      "Idempotency-Key": randomUUID(),
      "User-Agent": `chatty-cli/${CLI_VERSION}`,
    },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
  });
  const text = await resp.text();
  if (!resp.ok) {
    io.stderr.write(`Error: ${method} ${endpoint} failed (${resp.status}): ${text}\n`);
    return 1;
  }
  const updated = text ? JSON.parse(text) : {};
  if (flags.json) {
    io.stdout.write(JSON.stringify({ ok: true, action: isCreate ? "created" : "updated", bot: updated }) + "\n");
  } else {
    io.stdout.write(
      `${isCreate ? "Created" : "Updated"} bot ${updated.id || botId} (${updated.name || payload.name || ""})\n`,
    );
  }
  return 0;
}

function handleTemplateValidate(positionals, flags, io) {
  const filePath = positionals[2];
  if (!filePath) {
    io.stderr.write("Error: template file is required. Usage: chatty template validate <file.json>\n");
    return 1;
  }
  const { abs, data } = readJsonFile(filePath);
  const res = validateTemplate(data);
  if (flags.json) {
    io.stdout.write(JSON.stringify({ file: abs, ...res }, null, 2) + "\n");
  } else if (res.valid) {
    io.stdout.write(`VALID template: ${data.id} (${data.name}) [${abs}]\n`);
  } else {
    io.stderr.write(`INVALID template [${abs}]:\n`);
    for (const err of res.errors) {
      io.stderr.write(`  - ${err}\n`);
    }
  }
  return res.valid ? 0 : 1;
}

function handlePluginValidate(positionals, flags, io) {
  const filePath = positionals[2];
  if (!filePath) {
    io.stderr.write(
      "Error: manifest file is required. Usage: chatty plugin validate <chatty-plugin.json>\n",
    );
    return 1;
  }
  const { abs, data } = readJsonFile(filePath);
  const res = validatePluginManifest(data);
  if (flags.json) {
    io.stdout.write(JSON.stringify({ file: abs, ...res }, null, 2) + "\n");
  } else if (res.valid) {
    io.stdout.write(`VALID chatty-plugin.json: ${data.id}@${data.version} (${data.runtime}) [${abs}]\n`);
  } else {
    io.stderr.write(`INVALID chatty-plugin.json [${abs}]:\n`);
    for (const err of res.errors) {
      io.stderr.write(`  - ${err}\n`);
    }
  }
  return res.valid ? 0 : 1;
}

function handleIdentity(positionals, flags, multiFlags, io) {
  const action = positionals[1];
  if (action === "mint") {
    const customAttributes = {};
    for (const entry of multiFlags.attr || []) {
      const idx = String(entry).indexOf("=");
      if (idx <= 0) {
        io.stderr.write(`Error: invalid --attr "${entry}", expected key=value\n`);
        return 1;
      }
      const k = entry.slice(0, idx).trim();
      const v = parseScalarAttr(entry.slice(idx + 1));
      customAttributes[k] = v;
    }

    const signingSecret = flags.secret || process.env.CHATTY_SIGNING_SECRET;
    if (!signingSecret) {
      io.stderr.write("Error: signing secret required via --secret or CHATTY_SIGNING_SECRET\n");
      return 1;
    }

    const minted = mintIdentityToken({
      botId: flags["bot-id"],
      signingSecret,
      userId: flags["user-id"],
      email: flags.email,
      name: flags.name,
      phone: flags.phone,
      avatarUrl: flags["avatar-url"],
      customAttributes: Object.keys(customAttributes).length ? customAttributes : undefined,
      ttlSeconds: flags.ttl !== undefined ? Number(flags.ttl) : 300,
    });

    if (flags.json) {
      io.stdout.write(JSON.stringify(minted, null, 2) + "\n");
    } else {
      io.stdout.write(`Token:\n${minted.token}\n\nClaims:\n${JSON.stringify(minted.claims, null, 2)}\n`);
    }
    return 0;
  }

  if (action === "inspect") {
    const token = positionals[2] || flags.token;
    if (!token) {
      io.stderr.write("Error: token required. Usage: chatty identity inspect <jwt>\n");
      return 1;
    }
    const decoded = decodeJwt(token);
    io.stdout.write(JSON.stringify(decoded, null, 2) + "\n");
    return 0;
  }

  io.stderr.write(`Error: unknown identity subcommand "${action || ""}". Use "mint" or "inspect".\n`);
  return 1;
}

function handleWebhookVerify(flags, io) {
  const secret = flags.secret || process.env.CHATTY_WEBHOOK_SECRET;
  const signature = flags.signature;
  const rawPayloadArg = flags.payload;
  if (!secret || !signature || rawPayloadArg === undefined) {
    io.stderr.write(
      "Error: --secret (or CHATTY_WEBHOOK_SECRET), --payload, and --signature are required.\n",
    );
    return 1;
  }

  let rawBody;
  if (typeof rawPayloadArg === "string" && rawPayloadArg.startsWith("@")) {
    rawBody = readFileSync(resolve(rawPayloadArg.slice(1)));
  } else {
    rawBody = Buffer.from(String(rawPayloadArg), "utf8");
  }

  const res = verifyWebhook({
    rawBody,
    secret,
    signature,
    webhookId: flags["webhook-id"],
    timestamp: flags.timestamp,
    toleranceSeconds: flags.tolerance !== undefined ? Number(flags.tolerance) : 300,
    nowSeconds: flags.now !== undefined ? Number(flags.now) : undefined,
  });

  if (flags.json) {
    io.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else if (res.valid) {
    io.stdout.write(`VALID webhook signature (${res.scheme})\n`);
  } else {
    io.stderr.write(`INVALID webhook signature (${res.scheme}): ${res.reason}\n`);
  }
  return res.valid ? 0 : 1;
}

export async function runCli(
  argv,
  io = { stdout: process.stdout, stderr: process.stderr, fetch: globalThis.fetch },
) {
  let positionals;
  let flags;
  let multiFlags;
  try {
    ({ positionals, flags, multiFlags } = parseArgs(argv));
  } catch (err) {
    io.stderr.write(`Error: ${err instanceof Error ? err.message : String(err)}\n`);
    return 1;
  }

  if (flags.version && positionals.length === 0) {
    io.stdout.write(`${CLI_VERSION}\n`);
    return 0;
  }
  if (flags.help || positionals.length === 0) {
    printHelp(io.stdout);
    return 0;
  }

  const [group, sub] = positionals;
  try {
    if (group === "bot" && sub === "pull") {
      return await handleBotPull(positionals, flags, io);
    }
    if (group === "bot" && sub === "push") {
      return await handleBotPush(positionals, flags, io);
    }
    if (group === "template" && sub === "validate") {
      return handleTemplateValidate(positionals, flags, io);
    }
    if (group === "plugin" && sub === "validate") {
      return handlePluginValidate(positionals, flags, io);
    }
    if (group === "identity") {
      return handleIdentity(positionals, flags, multiFlags, io);
    }
    if (group === "webhook" && sub === "verify") {
      return handleWebhookVerify(flags, io);
    }
    io.stderr.write(`Error: unknown command "${positionals.join(" ")}"\n`);
    printHelp(io.stderr);
    return 1;
  } catch (err) {
    io.stderr.write(`Error: ${err instanceof Error ? err.message : String(err)}\n`);
    return 1;
  }
}
