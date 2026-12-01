# @personaliai/react-widget

The official React & Next.js SDK for [Chatty](https://chatty.personaliai.com) AI chatbots, headless streaming chat, commerce cards, and real-time LiveKit voice agents.

Designed with **tree-shakable subpath exports** so your root import stays lightweight (~7.4 KB ESM unminified / ~2.5 KB gzipped) with **zero LiveKit or heavy UI dependencies** unless explicitly imported.

---

## Installation

```bash
npm install @personaliai/react-widget
# or
yarn add @personaliai/react-widget
# or
pnpm add @personaliai/react-widget
```

LiveKit packages are marked as **optional peer dependencies**. Only install them if you use the `@personaliai/react-widget/voice` subpath:

```bash
npm install @livekit/components-react @livekit/components-styles livekit-client
```

---

## Subpath Exports & Bundle Footprint

| Subpath | Exports | Approximate ESM Size (unminified) | LiveKit Required? |
| :--- | :--- | :--- | :--- |
| `@personaliai/react-widget` | `<ChattyWidget />`, `<ChatWidget />`, `useChatty`, types | ~7.4 KB | No |
| `@personaliai/react-widget/chat` | `ChattyApiClient`, `useChattyChat`, `<ChattyChat />`, error & API types | ~34.2 KB | No |
| `@personaliai/react-widget/cards` | `<ProductCard />`, `<VideoCard />`, `<CheckoutCard />`, `<OrderCard />`, URL helpers | ~23.0 KB | No |
| `@personaliai/react-widget/voice` | `<VoiceAgent />`, `VoiceAgentHandle`, `VoiceAgentProps`, `ConfirmedMeeting` | ~100.1 KB | Yes |
| `@personaliai/react-widget/styles.css` | Stylesheet for `<VoiceAgent />` | ~15.2 KB | — |

---

## Quickstart

### 1. Floating Shadow DOM Widget (`@personaliai/react-widget`)

Mount `<ChattyWidget />` in your root layout. All props update reactively, lifecycle callbacks are supported, and unmount cleans up the injected widget cleanly.

```tsx title="app/layout.tsx (Next.js App Router)"
import { ChattyWidget } from "@personaliai/react-widget";

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        {children}
        <ChattyWidget
          botId="YOUR_BOT_UUID"
          position="right"
          color="#4F46E5"
        />
      </body>
    </html>
  );
}
```

#### GDPR Consent Gate & CSP Nonce Support

```tsx
<ChattyWidget
  botId="YOUR_BOT_UUID"
  consentRequired
  nonce={cspNonce}
  apiUrl="https://api.your-selfhosted-domain.com"
  onReady={(api) => console.log("Chatty ready", api)}
  onOpen={() => console.log("Widget opened")}
  onClose={() => console.log("Widget closed")}
/>
```

Call `useChatty().grantConsent()` (or `window.Chatty.grantConsent()`) once the visitor accepts cookies/analytics to load the widget assets.

---

### 2. Programmatic Control (`useChatty()`)

`useChatty()` is SSR-safe and works in React & Next.js Client Components:

```tsx title="components/HelpButtons.tsx"
"use client";

import { useChatty } from "@personaliai/react-widget";

export function HelpButtons() {
  const { open, close, toggle, openVoice, identify, logout, grantConsent } = useChatty();

  return (
    <div className="flex gap-3">
      <button onClick={open}>Chat with AI</button>
      <button onClick={() => openVoice("modal")}>Talk to Voice Agent</button>
      <button onClick={() => void grantConsent()}>Accept & Load Chat</button>
    </div>
  );
}
```

---

### 3. Headless Streaming Chat & Inline Component (`@personaliai/react-widget/chat`)

Build a completely custom UI with `useChattyChat` or `ChattyApiClient`, or drop in the inline `<ChattyChat />` component without `widget.js`:

```tsx
import { ChattyChat, useChattyChat, ChattyApiClient } from "@personaliai/react-widget/chat";

export function SupportPage() {
  return (
    <div style={{ height: 560, maxWidth: 480 }}>
      <ChattyChat
        botId="YOUR_BOT_UUID"
        apiUrl="https://api.chatty.personaliai.com"
        title="Product Support"
      />
    </div>
  );
}
```

Or drive your own UI headlessly:

```tsx
"use client";

import { useChattyChat } from "@personaliai/react-widget/chat";

export function CustomChat() {
  const { messages, sending, sendText, identify, logout, clearChat } = useChattyChat({
    botId: "YOUR_BOT_UUID",
  });
  // Render your own message list & composer
}
```

`ChattyApiClient` also works standalone in Node.js or edge runtimes with full SSE streaming (`sendMessageStream`), visitor identity (`identify` / `logout` with `X-Chatty-Visitor`), LiveKit voice token minting (`createVoiceToken`), and push subscription registration (`registerPushToken`).

---

### 4. Standalone Voice Agent (`@personaliai/react-widget/voice`)

```tsx
"use client";

import { useRef } from "react";
import { VoiceAgent, type VoiceAgentHandle } from "@personaliai/react-widget/voice";
import "@personaliai/react-widget/styles.css";

export function SupportVoice() {
  const voiceRef = useRef<VoiceAgentHandle>(null);

  return (
    <div className="max-w-md mx-auto h-[600px] rounded-2xl shadow-2xl overflow-hidden">
      <VoiceAgent
        ref={voiceRef}
        botId="YOUR_BOT_UUID"
        title="Voice Support Agent"
        visualizer="aura"
        showBooking
        onStateChange={(state) => console.log("Voice state:", state)}
      />
    </div>
  );
}
```

`VoiceAgentHandle` exposes `start()`, `stop()`, `toggleMicrophone()`, and `resetSession()`.

---

### 5. Rich Commerce & Media Cards (`@personaliai/react-widget/cards`)

```tsx
import {
  ProductCard,
  VideoCard,
  CheckoutCard,
  OrderCard,
} from "@personaliai/react-widget/cards";
```

All card components enforce strict `http:`/`https:` URL validation (`getSafeHref`) and verified payment gateway detection (`getVerifiedPaymentProvider`) to prevent XSS and checkout spoofing.

---

## `<ChattyWidget />` Props

| Prop | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `botId` | `string` | **Required** | Your bot's unique UUID from the Chatty dashboard. |
| `widgetUrl` | `string` | `"https://chatty.personaliai.com/widget.js"` | Custom `widget.js` script URL (for self-hosting). |
| `apiUrl` | `string` | Dashboard/default API | Optional backend API origin override (`data-api-url`). |
| `position` | `"right" \| "left" \| "bottom-right" \| "bottom-left"` | `"right"` | Corner anchor for the floating launcher and drawer. |
| `mode` | `"chat" \| "voice"` | `"chat"` | Launch mode (`"chat"` or `"voice"`). |
| `display` | `"drawer" \| "modal"` | `"drawer"` | Panel display layout (`"drawer"` or centered `"modal"`). |
| `launcher` | `"visible" \| "default" \| "none"` | `"visible"` | Set to `"none"` to hide the corner button and control via `useChatty()`. |
| `color` | `string` | Dashboard color | Hex color override for the launcher button. |
| `style` | `string` | Dashboard style | Visual preset override (`"minimal"`, `"playful"`, `"corporate"`, etc.). |
| `mobileFullscreen` | `boolean` | `true` | Expands full-screen on mobile viewports when open. |
| `teaser` | `boolean` | `true` | Shows the proactive greeting teaser bubble after delay. |
| `sound` | `boolean` | `true` | Plays audio chimes on incoming AI replies while closed. |
| `consentRequired` | `boolean` | `false` | GDPR consent gate: defers loading assets until `grantConsent()` is called. |
| `nonce` | `string` | `undefined` | Optional CSP nonce forwarded onto injected `<script>` and `<link>` tags. |
| `onReady` | `(api: ChattyAPI) => void` | `undefined` | Fires when the widget finishes mounting and the imperative API is ready. |
| `onOpen` | `() => void` | `undefined` | Fires when the panel opens. |
| `onClose` | `() => void` | `undefined` | Fires when the panel closes. |

---

## `<VoiceAgent />` Props

| Prop | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `botId` | `string` | **Required** | Bot UUID configured in Chatty Voice Studio. |
| `backendUrl` | `string` | `"https://api.chatty.personaliai.com"` | Chatty backend API origin for token minting and reset. |
| `sessionId` | `string` | Auto-generated client-side | Stable session ID (deferred to client `useEffect` when omitted for SSR hydration safety). |
| `title` | `string` | `"Voice agent"` | Header title rendered at the top of the voice panel. |
| `visualizer` | `"wave" \| "bar" \| "grid" \| "radial" \| "aura"` | `"aura"` | Real-time audio waveform visualizer style. |
| `requireConsent` | `boolean` | `true` | Prompts for microphone consent before connecting. |
| `showBooking` | `boolean` | `true` | Enables in-call verified calendar slot selection. |
| `widgetToken` | `string` | `undefined` | Optional signed widget origin token (`x-widget-token`). |
| `visitorToken` | `string` | `undefined` | Optional visitor identity token (`x-chatty-visitor`). |
| `language` | `string` | `"en-US"` | Session locale for STT/TTS. |
| `onStateChange` | `(state: string) => void` | `undefined` | Callback for LiveKit connection / agent state transitions. |
| `onTranscript` | `(messages: ReceivedMessage[]) => void` | `undefined` | Callback whenever LiveKit transcript messages update. |
| `onSessionReset` | `(newSessionId: string) => void` | `undefined` | Callback after `resetSession()` clears backend history and rotates session ID. |
| `onError` | `(error: Error) => void` | `undefined` | Callback on token or LiveKit connection failure. |

---

## License

MIT
