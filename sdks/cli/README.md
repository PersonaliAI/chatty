# @personaliai/chatty-cli

Official zero-dependency Node.js Developer CLI for the **Chatty** Enterprise AI platform.

## Installation

```bash
npm install -g @personaliai/chatty-cli
# Or run directly via npx:
npx @personaliai/chatty-cli --help
```

## Commands

### Bot Config-as-Code (`pull` / `push`)

```bash
# Use an OAuth access token (`chatty_oat_*`) for full bot creation (`--create`) & multi-bot ops,
# or a single-bot API key (`chatty_sk_*`) for pulling/updating a single existing bot.
export CHATTY_API_KEY="chatty_oat_..."

# Pull a bot configuration snapshot to a local JSON file
chatty bot pull <botId> --out bot.json

# Push updates back to Chatty (with automatic Idempotency-Key)
chatty bot push bot.json

# Or create a new bot from a local config/template JSON (flag order is flexible)
chatty bot push --create bot.json
```

### Validate Starter Templates

```bash
chatty template validate templates/saas-customer-support.json
```

### Validate Plugin Manifests (`chatty-plugin.json` v1.0)

```bash
chatty plugin validate chatty-plugin.json
```

Enforces `schema_version == "1.0"`, strict SemVer, HTTPS-only endpoints (no embedded credentials), allowlisted scopes, valid lifecycle hook stages, and unique tool/channel names.

### Mint & Inspect Contact Identity JWTs

```bash
# Prefer CHATTY_SIGNING_SECRET env var so secrets are not exposed in process lists (`ps`)
export CHATTY_SIGNING_SECRET="..."

chatty identity mint \
  --bot-id 11111111-2222-4333-8444-555555555555 \
  --user-id usr_42 \
  --email jane@acme.com \
  --name "Jane Doe" \
  --attr plan=enterprise \
  --attr seats=50 \
  --ttl 300

chatty identity inspect <jwt>
```

### Verify Standard Webhooks & Legacy Signatures

```bash
# Prefer CHATTY_WEBHOOK_SECRET env var so secrets are not exposed in process lists (`ps`)
export CHATTY_WEBHOOK_SECRET="whsec_..."

# Standard Webhooks (with <= 300s replay guard)
chatty webhook verify \
  --webhook-id msg_abc123 \
  --timestamp 1760000000 \
  --signature "v1,<base64>" \
  --payload @payload.json

# Legacy X-Chatty-Signature
chatty webhook verify \
  --signature "sha256=<hex>" \
  --payload '{"event":"lead.created"}'
```

## Testing

```bash
npm test
```
