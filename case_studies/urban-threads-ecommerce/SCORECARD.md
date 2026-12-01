# Reference Architecture Blueprint — E-Commerce Storefront (Urban Threads)

> **Note:** This document is a **reference architecture blueprint and evaluation rubric** for deploying Chatty with WooCommerce/Shopify catalogs, order tracking, and verified payment checkout flows. It is not a customer testimonial and does not report production customer telemetry.

## Recommended Configuration

- **Starter Template:** [`templates/ecommerce-store.json`](../../templates/ecommerce-store.json)
- **Channels:** WordPress/WooCommerce Plugin (`v1.3.0`), Web Widget, WhatsApp, Instagram DM
- **Required Enterprise Security Controls:**
  - Connect WooCommerce using read-only catalog API keys and verified webhook signatures.
  - Keep `allow_custom_checkout_amount` disabled so checkout tools resolve prices strictly from server-side verified catalog SKUs.
  - Confirm paid orders exclusively via cryptographically verified Stripe/Polar/PayPal/LemonSqueezy webhooks (never on public GET return URLs).

## Pre-Production Verification Checklist

| Dimension | Target | Verification Method |
|---|---|---|
| Catalog SKU price integrity | 0 prompt-injected price overrides | `tests/test_p0_webhooks_mcp_oauth.py` |
| Rich-card link safety (`ProductCard`, `CheckoutCard`, `OrderCard`) | 100% `https:`/`http:` allowlisted | `frontend/scripts/test-security-hardening.mjs` |
| Order status privacy | Verified contact identity or order token required | Identity & booking isolation tests |
