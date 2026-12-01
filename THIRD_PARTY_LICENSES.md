# Third-Party Licenses & Open-Source Disclosures

This document summarizes the licensing boundaries of **Chatty by PersonaliAI** and its notable direct and transitive third-party components. Machine-readable CycloneDX Software Bills of Materials (SBOMs) are generated automatically for every tagged release (`v*.*.*`) and attached to [GitHub Releases](https://github.com/PersonaliAI/chatty/releases).

---

## 1. Repository License Boundaries

| Component / Path | License | Notes |
|---|---|---|
| **Chatty Core** (`backend/`, `frontend/`, `deploy/`, `docs/`) | **MIT** | Permissive open-source license; commercial use, modification, and redistribution permitted. |
| **React Widget SDK** (`frontend/packages/chatty-react`) | **MIT** | Published as `@personaliai/react-widget`. |
| **Native Mobile SDKs** (`sdks/android`, `sdks/flutter`, `sdks/ios`, `sdks/react-native`) | **MIT** | Independent submodules linked via git submodule references. |
| **WordPress Plugin Submodule** (`integrations/wordpress/chatty-wordpress-plugin`) | **GPL-2.0-or-later** | Independent WordPress.org plugin repository. Distributed separately under GPLv2+ as required by WordPress; interacts with Chatty exclusively over standard HTTP/JavaScript widget boundaries and does **not** re-license Chatty Core. |

---

## 2. Notable Model & Runtime License Disclosures

| Component | License / SPDX Identifier | Scope & Conditions |
|---|---|---|
| **LiveKit Agents Turn-Detector Model Weights** (optional, fetched in `backend/Dockerfile.voice-worker` via `livekit.agents download-files`) | `LicenseRef-LiveKit-Model` | Applies **only** when building/deploying the optional `chatty-voice-worker` image with LiveKit's turn-detector model weights. Core API (`chatty-api`) and Frontend (`chatty-frontend`) images do **not** include these weights. Review the upstream LiveKit Model License before redistributing pre-fetched weights. |
| **Silero VAD Model Weights** (optional, fetched in `backend/Dockerfile.voice-worker`) | **MIT** | Voice Activity Detection weights downloaded inside the voice worker container. |

---

## 3. Notable Copyleft / Weak-Copyleft Transitive Dependencies

Chatty avoids strong copyleft (GPL/AGPL) dependencies in its core MIT runtime. The following weak-copyleft or file-level copyleft packages appear as unmodified standard library dependencies:

| Package | Ecosystem | License | Usage & Compliance |
|---|---|---|---|
| `psycopg2-binary` | Python (`backend/requirements.txt`) | **LGPL-3.0-or-later** (with OpenSSL exception) | Unmodified PostgreSQL driver invoked via Python DB-API 2.0 interface; standard dynamic library usage permitted without altering Chatty's MIT license. |
| `certifi` | Python (transitive via `httpx` / `requests`) | **MPL-2.0** | Unmodified Mozilla CA bundle; file-level weak copyleft. |
| `chardet` / `charset-normalizer` | Python (transitive) | **MIT** / **LGPL-2.1** (if installed) | Unmodified standard character detection library. |

---

## 4. Major Permissive Dependencies (Non-Exhaustive)

### Backend (Python)
- **FastAPI**, **Uvicorn**, **Pydantic**, **PyJWT**, **PyYAML**, **python-dotenv**, **redis-py**, **pypdf**, **python-docx**, **openpyxl**, **markitdown**, **litellm**, **mcp** — MIT / BSD-3-Clause
- **cryptography** — Dual-licensed Apache-2.0 OR BSD-3-Clause
- **google-genai**, **google-cloud-aiplatform**, **livekit-api**, **livekit-agents** — Apache-2.0
- **httpx**, **Pillow**, **sentry-sdk** — BSD / MIT-CMU

### Frontend (Node.js / TypeScript)
- **Next.js**, **React**, **React DOM**, **Tailwind CSS**, **Radix UI**, **Base UI**, **Framer Motion / Motion**, **Tiptap**, **@xyflow/react**, **@fullcalendar/\***, **react-markdown**, **KaTeX**, **@supabase/supabase-js** — MIT
- **Lucide Icons** — ISC
- **@livekit/components-react**, **livekit-client**, **Firebase JS SDK** — Apache-2.0
- **Leaflet** — BSD-2-Clause

---

## 5. Removed Proprietary / Restricted Dependencies

- **`gsap` (GreenSock Animation Platform)**: Previously present in early prototypes under GreenSock's standard commercial/non-OSI license, **`gsap` has been completely removed** from `frontend/package.json` and `frontend/package-lock.json`. All frontend animations use MIT-licensed `framer-motion` / `motion` and CSS transitions.

---

## 6. Generating an Up-to-Date SBOM Locally

Every release publishes signed CycloneDX SBOMs (`sbom-chatty-api-*.cdx.json`, `sbom-chatty-frontend-*.cdx.json`, `sbom-chatty-voice-worker-*.cdx.json`). You can also generate one locally using Syft:

```bash
syft dir:. -o cyclonedx-json=sbom-local.cdx.json
```

For licensing questions, contact `legal@personaliai.com`.
