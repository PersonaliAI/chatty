# Optional integrations

This directory contains integrations that are released separately from the
Chatty application. They are linked as Git submodules so their histories,
release cycles, and build systems remain independent.

## WordPress

`wordpress/chatty-wordpress-plugin` links the official open-source **Chatty by
PersonaliAI** WordPress plugin (`chatty-by-personaliai`, v1.3.0+), supporting
global floating embeds, `[chatty_widget]` / `[personaliai_chat]` shortcodes,
self-hosted Chatty URLs, server-minted `chatty_identity_jwt` user
identification, WooCommerce HPOS compatibility, and WordPress multisite cleanup.

Clone it with submodules enabled:

```bash
git clone --recurse-submodules https://github.com/PersonaliAI/chatty.git
```

For an existing checkout:

```bash
git submodule update --init --recursive
```

The iOS, Android, React Native, and Flutter SDKs are maintained in `sdks/` and
published through their respective package registries.

## LiveKit voice agent

See [`voice-agent.md`](voice-agent.md) for the token contract, embedded widget
behavior, provider/BYOK model, and native SDK integration. The browser widget
uses official LiveKit React controls and real-time session transcript UI;
credentials remain server-side.
