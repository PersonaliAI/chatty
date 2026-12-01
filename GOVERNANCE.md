# Chatty Project Governance

This document defines how **Chatty by PersonaliAI** is governed, how technical and architectural decisions are made, and how contributors advance to maintainer roles.

---

## 1. Guiding Principles

1. **Open-Core Integrity**: The Chatty core platform (`backend/`, `frontend/`, `frontend/packages/chatty-react`, `deploy/`) is open-source under the [MIT License](LICENSE). Security controls, audit logging, GDPR tooling, and self-hosting capabilities are first-class citizens, not paywalled afterthoughts.
2. **Meritocratic Stewardship**: Commit access and review authority are earned through sustained, high-quality contributions, adherence to the [Code of Conduct](CODE_OF_CONDUCT.md), and demonstrated care for security and backward compatibility.
3. **Transparent Decision-Making**: Significant architectural, protocol, or breaking changes are documented in public GitHub Issues, Pull Requests, or Architecture Decision Records (`docs/adr/`).
4. **Security-First Engineering**: Any change affecting authentication, cryptography, SSRF/network boundaries, RBAC, webhooks, or container/CI infrastructure requires explicit sign-off from `@PersonaliAI/security` or `@PersonaliAI/infra` as enforced by [`.github/CODEOWNERS`](.github/CODEOWNERS).

---

## 2. Project Roles

### Contributors
Anyone who opens issues, participates in discussions, improves documentation, reports bugs, or submits pull requests in accordance with [CONTRIBUTING.md](CONTRIBUTING.md) and the Developer Certificate of Origin (DCO).

### Area Reviewers
Trusted community members or team engineers with deep expertise in a specific subsystem (Backend, Frontend, SDKs, Integrations, Docs, Infrastructure) who review pull requests, triage issues, and provide non-binding or subsystem-scoped reviews.

### Maintainers
Active stewards listed in [MAINTAINERS.md](MAINTAINERS.md) with merge authority over one or more subsystems defined in `.github/CODEOWNERS`. Maintainers are responsible for:
- Reviewing and merging PRs that pass all required CI gates.
- Enforcing coding standards, test coverage, and migration safety.
- Participating in security triage and release verification.
- Mentoring contributors and upholding the [Code of Conduct](CODE_OF_CONDUCT.md).

### Core Steering Maintainers (`@PersonaliAI/core`)
Senior maintainers responsible for cross-cutting architectural direction, release management, security advisories, licensing compliance, and governance amendments.

### Security Response Team (`@PersonaliAI/security`)
Dedicated maintainers authorized to triage private vulnerability reports submitted through GitHub Security Advisories or `security@personaliai.com`, coordinate CVE disclosures, and issue emergency security releases.

---

## 3. Decision-Making Process

### Routine Changes (Bug Fixes, Docs, Non-Breaking Features)
- Decided by **lazy consensus** via Pull Request review.
- Requires at least **1 approving review** from a CODEOWNER for the affected subsystem and all mandatory CI checks passing.
- Security-sensitive paths require explicit review from `@PersonaliAI/security`.

### Significant Architectural or Breaking Changes (ADRs / RFCs)
Proposals that introduce breaking API/schema changes, new runtime dependencies, protocol shifts, or licensing changes require an Architecture Decision Record (`docs/adr/NNNN-title.md`) or GitHub Discussion RFC:
1. Open an RFC issue or PR with a draft ADR outlining context, alternatives, security impact, and migration path.
2. Allow a minimum **7-day public comment period** for maintainers and community stakeholders.
3. Approval requires consensus among Core Steering Maintainers with no unresolved blocking technical objection.
4. If consensus cannot be reached, Core Steering Maintainers hold a formal vote requiring a **two-thirds (2/3) supermajority**.

---

## 4. Release & Versioning Policy

Chatty adheres to **Semantic Versioning 2.0.0** (`MAJOR.MINOR.PATCH`):
- **`PATCH`** (`x.y.Z`): Backward-compatible bug fixes and security patches.
- **`MINOR`** (`x.Y.0`): Backward-compatible features, new integrations, and additive database migrations.
- **`MAJOR`** (`X.0.0`): Breaking API, schema, or deployment-contract changes with documented upgrade guides.

Security fixes are backported to the **current minor release line** and the **immediately preceding minor release line** (see [SECURITY.md](SECURITY.md)).

---

## 5. Becoming a Maintainer & Emeritus Status

- **Nomination**: Any existing Maintainer may nominate a Contributor who has demonstrated sustained, high-quality contributions over at least 3 months.
- **Approval**: Nomination passes by 2/3 approval of `@PersonaliAI/core` with no unaddressed Code of Conduct concerns.
- **Emeritus**: Maintainers who are inactive for 6+ months or choose to step back transition gracefully to Emeritus status in [MAINTAINERS.md](MAINTAINERS.md) with gratitude for their stewardship, and may return to active status upon request and core approval.

---

## 6. Governance Changes

Modifications to `GOVERNANCE.md` require a Pull Request open for at least 14 days and a 2/3 supermajority approval from Core Steering Maintainers.
