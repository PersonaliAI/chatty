# Reference Architecture Blueprint — Real Estate Lead Qualification (Metro Realty Group)

> **Note:** This document is a **reference architecture blueprint and evaluation rubric** for deploying Chatty for property inquiries, viewing bookings, and omnichannel lead capture. It is not a customer testimonial and does not report production customer telemetry.

## Recommended Configuration

- **Starter Template:** [`templates/real-estate-agency.json`](../../templates/real-estate-agency.json)
- **Channels:** Web Widget, WhatsApp Cloud API, Instagram DM, Voice Agent (LiveKit)
- **Required Enterprise Security Controls:**
  - Configure fail-closed webhook signing secrets for Meta/WhatsApp and outbound CRM webhooks.
  - Enable strict calendar slot locking & signed booking reschedule/cancel tokens.
  - Enforce domain allowlists and per-IP rate limits on public listing embeds.

## Pre-Production Verification Checklist

| Dimension | Target | Verification Method |
|---|---|---|
| Lead qualification capture (budget, neighborhood, timeline) | Structured fields in `chatty_leads.custom_fields` | Lead capture integration test |
| Viewing scheduler timezone fidelity | IANA timezone preserved end-to-end | Booking engine timezone test suite |
| Omnichannel signature enforcement | 100% reject unsigned webhooks (`401`) | `tests/test_p0_webhooks_mcp_oauth.py` |
