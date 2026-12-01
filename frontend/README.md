<div align="center">

<img src="public/chatty-icon.png" alt="Chatty" width="88" /> <img src="public/readme-icon.png" alt="Chatty" width="88" />

# Chatty Frontend

**Next.js 16 frontend for Chatty — Dashboard, Visual Flow Builder, embeddable Shadow DOM widget, and `@personaliai/react-widget` SDK.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](../LICENSE)
[![Next.js](https://img.shields.io/badge/Next.js-16-black?logo=next.js)](https://nextjs.org)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-v4-38B2AC?logo=tailwind-css&logoColor=white)](https://tailwindcss.com)

[Chatty Cloud](https://chatty.personaliai.com) · [Documentation](https://docs.chatty.personaliai.com) · [Root Index](../DOCUMENTATION.md)

</div>

---

## Directory Structure

```text
src/app/                Next.js 16 App Router (Dashboard, Auth, Embeds, Legal DPA/Subprocessors, Landing)
src/components/         UI components (Tailwind CSS v4, Base UI, Radix UI, Framer Motion, Lucide icons)
patches/                patch-package patches (livekit-client+2.22.3.patch) applied during npm ci
packages/
└── chatty-react/       @personaliai/react-widget SDK (v0.3.0) & Shadow DOM bundle builder
public/                 Static assets, icons, and compiled widget loader (widget.js, chatty-app.js, chatty-app.css)
scripts/                Unit/security test harnesses, WCAG contrast verification, design-token drift checks
```

## Embedding the Chatty Widget

### 1. Universal Script Embed (Shadow DOM)

```html
<script
  src="https://chatty.personaliai.com/widget.js"
  data-id="YOUR_BOT_UUID"
  defer
></script>
```

The script mounts inside an isolated **Shadow DOM** container — zero CSS bleed, zero iframe blur.

### 2. LiveKit Voice Agent Embed

```html
<!-- Voice Launcher Mode -->
<script
  src="https://chatty.personaliai.com/widget.js"
  data-id="YOUR_BOT_UUID"
  data-mode="voice"
  data-display="modal"
  defer
></script>
```

### 3. React / Next.js SDK (`@personaliai/react-widget`)

```tsx
import { ChattyWidget, VoiceAgent } from "@personaliai/react-widget";
import "@personaliai/react-widget/styles.css";

// Floating Chat or Voice Widget
<ChattyWidget botId="YOUR_BOT_UUID" mode="voice" display="modal" />

// Standalone Inline Voice UI with Reactive Visualizer
<VoiceAgent botId="YOUR_BOT_UUID" visualizer="aura" />
```

Headless sub-path exports are also available via `@personaliai/react-widget/chat`, `@personaliai/react-widget/voice`, and `@personaliai/react-widget/cards`.

---

## Local Development

```bash
cd frontend
cp .env.example .env.local
npm ci
npm run dev   # http://localhost:3000
```

> **Note**: `npm ci` runs `postinstall` (`patch-package`) to apply `patches/livekit-client+2.22.3.patch`. In Docker builds, `frontend/Dockerfile` copies `patches/` before running `npm ci`.

---

## Verification & Quality Gates

```bash
npx tsc --noEmit               # Strict TypeScript check
npm run lint                   # ESLint
npm run test:all               # Visitor identity, rich content, widget history, and security hardening tests
npm run test:design-snapshot   # Widget design-token drift check
npm run test:contrast          # WCAG AA/AAA color contrast verification
npm audit --audit-level=high   # Dependency vulnerability audit
```

### Building & Testing `@personaliai/react-widget`

```bash
cd packages/chatty-react
npm ci
npm run build
npm test
```

---

## E-Commerce & Operations Documentation

For WooCommerce catalog synchronization, omnichannel routing, and production deployment runbooks, see:
- [WooCommerce Guide](https://docs.chatty.personaliai.com/guides/woocommerce)
- [Self-Hosting Guide](https://docs.chatty.personaliai.com/guides/self-hosting)
- [Operations Runbook](../backend/docs/OPERATIONS.md)

## License

MIT — see [`LICENSE`](../LICENSE).
