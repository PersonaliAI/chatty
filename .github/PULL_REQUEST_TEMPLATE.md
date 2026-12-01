## Description
<!-- Summarize the changes in this PR and explain *why* they are needed. -->

## Type of Change
<!-- Use Conventional Commits in your PR title, e.g. `feat(api): ...`, `fix(security): ...`, `chore(ci): ...` -->
- [ ] Bug fix (`fix:`) — non-breaking change that fixes an issue
- [ ] New feature (`feat:`) — non-breaking change that adds functionality
- [ ] Security hardening (`fix(security):`)
- [ ] Breaking change (`feat!:` / `fix!:`) — requires migration notes below
- [ ] Documentation / Governance (`docs:`)
- [ ] DevOps / CI / Helm (`ci:` / `build:` / `chore:`)

## Related Issues
Closes #

## Verification Executed Locally
<!-- Check all commands you ran locally before requesting review -->
- [ ] Backend unit & voice tests: `cd backend && pytest tests/ voice_agent_cli/tests/ -q`
- [ ] Backend static checks: `cd backend && ruff check . && mypy --config-file pyproject.toml && bandit -c pyproject.toml -r main.py app plugins`
- [ ] Frontend typecheck, lint & tests: `cd frontend && npx tsc --noEmit && npm run lint && npm run test:all`
- [ ] React SDK build & test (if touched): `cd frontend/packages/chatty-react && npm run build && npm test`
- [ ] Compose / YAML / Helm validation (if touched)

## Contributor Checklist
- [ ] My commits follow [Conventional Commits](https://www.conventionalcommits.org/)
- [ ] All commits include a Developer Certificate of Origin sign-off (`git commit -s` / `Signed-off-by: Name <email>`)
- [ ] I have added or updated tests covering my changes
- [ ] I have updated relevant documentation (`README.md`, `docs/`, `CLAIMS_REGISTER.md`, or `CHANGELOG.md`)
- [ ] No secrets, tokens, private keys, or live credentials are included anywhere in this PR
