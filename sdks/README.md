# Chatty Official SDKs & Developer CLI

Official Chatty **Client SDKs** (mobile, desktop, and web text + LiveKit Voice Agents), **Enterprise Server SDKs** (Node.js/TypeScript and Python), and **Developer CLI** (`chatty-cli`).

## Client SDKs (Mobile & Web)

| SDK | Platform / Language | Voice Agent UI Component | Token Helper |
| :--- | :--- | :--- | :--- |
| **`ios`** | iOS / Swift / SwiftUI | `ChattyVoiceView(botId: "...")` | `ChattyClient.createVoiceToken(...)` |
| **`android`** | Android / Kotlin / Jetpack Compose | `ChattyVoiceScreen(botId = "...")` | `ChattyApi.createVoiceToken(...)` |
| **`@personaliai/react-native`** | iOS & Android / TypeScript | `<ChattyVoiceView botId="..." />` | `ChattyClient.createVoiceToken(...)` |
| **`flutter`** | iOS, Android, Web / Dart | `ChattyVoiceScreen(botId: '...')` | `ChattyClient.createVoiceToken(...)` |
| **`@personaliai/react-widget`** | React / Next.js / Web | `<VoiceAgent botId="..." />` / `<ChattyWidget mode="voice" />` | Built-in LiveKit Session Manager |
| **`widget.js`** | Vanilla HTML / JavaScript | `<script data-mode="voice" data-display="modal">` | `window.Chatty.openVoice()` |

## Enterprise Server SDKs & Developer CLI

| Package | Directory | Language / Runtime | Capabilities |
| :--- | :--- | :--- | :--- |
| **`@personaliai/chatty-node`** | [`sdks/node/`](./node/) | TypeScript / Node.js 18+ (zero runtime deps, ESM + CJS) | `mintIdentityToken`, `verifyWebhookSignature` (Standard Webhooks + legacy HMAC), `ChattyServerClient` (`bots`, `knowledge`, `leads`, `webhooks`, `gdpr`, `orgs`, `plugins`, MCP servers) with `Idempotency-Key` & 429/5xx retries |
| **`chatty-sdk`** | [`sdks/python/`](./python/) | Python 3.10+ (zero mandatory runtime deps, optional `httpx`) | `mint_identity_token`, `verify_webhook_signature` (Standard Webhooks + legacy HMAC), sync `ChattyClient` & async `AsyncChattyClient` (`bots`, `knowledge`, `leads`, `webhooks`, `gdpr`, `orgs`, `plugins`, MCP servers) |
| **`@personaliai/chatty-cli`** | [`sdks/cli/`](./cli/) | Node.js 18+ CLI (`chatty`) | `bot pull/push` (config-as-code), `template validate`, `plugin validate` (`chatty-plugin.json` v1.0), `identity mint/inspect`, `webhook verify` |

---

## Repository Submodules

These SDKs are maintained as independent open-source packages and linked as Git submodules for repository discoverability:

```bash
git clone --recurse-submodules https://github.com/PersonaliAI/chatty.git
```

For an existing checkout:

```bash
git submodule update --init --recursive
```

---

## Voice Agent Integration

Every Chatty SDK provides two integration paths for voice:

### Option 1: Drop-In Voice Agent UI (Recommended)

Each SDK provides a pre-built, production-ready Voice Agent component that embeds the official Chatty voice surface (featuring real-time WebRTC audio, reactive waveform visualizers, live speech transcription cards, session reset, and interactive meeting booking):

#### iOS (SwiftUI)

```swift
import SwiftUI
import ChattySDK

struct SupportScreen: View {
    var body: some View {
        ChattyVoiceView(botId: "YOUR_BOT_UUID")
            .edgesIgnoringSafeArea(.all)
    }
}
```

#### Android (Jetpack Compose)

```kotlin
import androidx.compose.runtime.Composable
import com.personaliai.chatty.ChattyVoiceScreen

@Composable
fun SupportScreen() {
    ChattyVoiceScreen(botId = "YOUR_BOT_UUID")
}
```

#### Flutter

```dart
import 'package:flutter/material.dart';
import 'package:chatty_flutter/chatty_flutter.dart';

class SupportScreen extends StatelessWidget {
  const SupportScreen({super.key});

  @override
  Widget build(BuildContext context) {
    return const Scaffold(
      body: SafeArea(
        child: ChattyVoiceScreen(botId: 'YOUR_BOT_UUID'),
      ),
    );
  }
}
```

#### React Native

```tsx
import React from "react";
import { View, StyleSheet } from "react-native";
import { ChattyVoiceView } from "@personaliai/react-native";

export function SupportScreen() {
  return (
    <View style={styles.container}>
      <ChattyVoiceView botId="YOUR_BOT_UUID" />
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
});
```

---

### Option 2: Custom LiveKit Client with `createVoiceToken`

If you are building your own fully custom native LiveKit audio interface, use `ChattyClient.createVoiceToken` (optionally after `ensureIdentity()` for credentialed `ci-*` sessions):

```ts
// Example: React Native / TypeScript (@personaliai/react-native)
import { ChattyClient } from "@personaliai/react-native";

const chattyClient = new ChattyClient({ botId: "YOUR_BOT_UUID" });
const identity = await chattyClient.ensureIdentity();

const tokenData = await chattyClient.createVoiceToken({
  sessionId: identity.session_id,
  participantName: "Visitor",
  visitorTimezone: "America/New_York",
  roomNonce: "nonce-xyz", // optional fresh nonce for reconnects
  voiceLanguage: "en-US", // optional BCP-47 language override or "auto"
});

// Connect tokenData.serverUrl and tokenData.participantToken with @livekit/react-native
await room.connect(tokenData.serverUrl, tokenData.participantToken);
```

```dart
// Example: Flutter (chatty_flutter)
final chattyClient = ChattyClient('YOUR_BOT_UUID');
final identity = await chattyClient.ensureIdentity();

final tokenData = await chattyClient.createVoiceToken(
  identity.sessionId,
  participantName: 'Visitor',
  visitorTimezone: 'America/New_York',
  roomNonce: 'nonce-xyz',
  voiceLanguage: 'en-US',
);

// Connect tokenData.serverUrl and tokenData.participantToken with livekit_client
```

### Security & Privacy Contract

- **Zero Secret Leakage**: The token endpoint returns a single, tenant-scoped, time-limited participant JWT (`participantToken` + `serverUrl`). It **never** returns LiveKit API secrets or model provider BYOK keys.
- **Session Isolation**: Each voice conversation generates a dedicated LiveKit room nonce. Memory reset endpoints (`POST /api/widget/voice/reset`) require a credentialed `ci-*` visitor session (`X-Chatty-Visitor`) or operator JWT so arbitrary conversation history cannot be wiped.
