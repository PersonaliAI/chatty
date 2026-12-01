# Chatty Frontend — AI Coding Agent Guidelines

See [`AGENTS.md`](AGENTS.md) for Next.js 16 App Router conventions and version-specific APIs.

## Canonical Monorepo Policy

`PersonaliAI/chatty` is the **single canonical repository** containing `frontend/`, `backend/`, `deploy/`, and `docs/`. There is no separate frontend mirror repository or mirroring script — commit and push frontend changes directly to this repository.

## Required Local Checks Before Finishing Frontend Changes

```bash
cd frontend
npx tsc --noEmit
npm run lint
npm run test:all
npm run test:design-snapshot
npm run test:contrast
```

If you modify `frontend/packages/chatty-react/`, also run:

```bash
cd frontend/packages/chatty-react
npm run build
npm test
```
