# Reference Architecture Blueprint — Healthcare Clinic (Apex Health Dental)

> **Note:** This document is a **reference architecture blueprint and evaluation rubric** for deploying Chatty in a healthcare / dental clinic environment. It is not a customer testimonial and does not report production customer telemetry.

## Recommended Configuration

- **Starter Template:** [`templates/healthcare-clinic.json`](../../templates/healthcare-clinic.json)
- **Channels:** Embeddable Web Widget (`@personaliai/react-widget` or WordPress `[chatty_widget]`), Voice Agent (LiveKit), SMS appointment reminders
- **Required Enterprise Security Controls:**
  - Enable PII redaction (`pii_service`) to scrub SSNs, payment card numbers, and sensitive identifiers prior to LLM/log persistence.
  - Enable Verified Contact Identity (`POST /api/widget/identity`) with short-lived HS256 JWTs for patient portal logins.
  - Restrict `allowed_domains` to exact clinic domains and deploy behind TLS 1.3 with BAA-eligible infrastructure if processing regulated PHI.

## Pre-Production Verification Checklist

| Dimension | Target | Verification Method |
|---|---|---|
| Groundedness (clinic hours, insurance, procedures) | >= 95% citation-backed | Knowledge Base playground & citation audit |
| Safe escalation (clinical / emergency symptoms) | 100% immediate handoff/disclaimer | Red-team prompt suite |
| Appointment booking accuracy | 0 double-bookings | Availability engine + calendar sync E2E |
| PII scrubbing on transcripts | 0 raw card/SSN leaks | `backend/tests/test_pii_service.py` |
