import asyncio
from types import SimpleNamespace

from voice_agent_cli.config import VoiceSettings
from voice_agent_cli.organization import OrganizationError, OrganizationRepository


class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, table, rows):
        self.table = table
        self.rows = rows
        self.filters = []

    def select(self, _columns):
        return self

    def ilike(self, column, value):
        self.filters.append((column, value))
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def order(self, _column, desc=False):
        return self

    def limit(self, _count):
        return self

    def execute(self):
        rows = self.rows
        for column, value in self.filters:
            rows = [
                row
                for row in rows
                if str(row.get(column, "")).lower() == str(value).lower()
            ]
        return _Result(rows)


class _Supabase:
    def __init__(self):
        self.tables = {
            "users": [
                {"id": "owner-1", "auth_user_id": "owner-1", "email": "tenant-a@example.com"},
                {"id": "owner-2", "auth_user_id": "owner-2", "email": "tenant-b@example.com"},
            ],
            "chatty_bots": [
                {"id": "bot-1", "user_id": "owner-1", "name": "Tenant A Bot"},
                {"id": "bot-2", "user_id": "owner-2", "name": "Tenant B Bot"},
            ],
        }

    def table(self, name):
        return _Query(name, self.tables[name])


def test_dynamic_multi_tenant_resolution_by_bot_id(monkeypatch):
    monkeypatch.delenv("VOICE_ORGANIZATION_EMAIL", raising=False)
    monkeypatch.delenv("CHATTY_BOT_ID", raising=False)
    supabase = _Supabase()

    async def run_db(fn):
        return fn()

    modules = SimpleNamespace(
        supabase=supabase,
        run_db=run_db,
        agent_tools=None,
        doc_rag=None,
        widget_brain=None,
    )
    monkeypatch.setattr(
        "voice_agent_cli.organization.load_chatty_core", lambda _settings: modules
    )
    settings = VoiceSettings.from_env(env_file="")
    repo = OrganizationRepository(settings, load_plugins=False)

    org_a = asyncio.run(repo.resolve(bot_id_override="bot-1"))
    org_b = asyncio.run(repo.resolve(bot_id_override="bot-2"))

    assert org_a.owner_user["email"] == "tenant-a@example.com"
    assert org_a.bot["id"] == "bot-1"
    assert org_b.owner_user["email"] == "tenant-b@example.com"
    assert org_b.bot["id"] == "bot-2"


def test_resolver_is_bound_to_the_configured_owner_when_pinned(monkeypatch):
    monkeypatch.setenv("VOICE_ORGANIZATION_EMAIL", "tenant-a@example.com")
    monkeypatch.delenv("CHATTY_BOT_ID", raising=False)
    supabase = _Supabase()

    async def run_db(fn):
        return fn()

    modules = SimpleNamespace(
        supabase=supabase,
        run_db=run_db,
        agent_tools=None,
        doc_rag=None,
        widget_brain=None,
    )
    monkeypatch.setattr(
        "voice_agent_cli.organization.load_chatty_core", lambda _settings: modules
    )
    settings = VoiceSettings.from_env(env_file="")

    organization = asyncio.run(
        OrganizationRepository(settings, load_plugins=False).resolve()
    )

    assert organization.owner_user["email"] == "tenant-a@example.com"
    assert organization.bot["user_id"] == organization.owner_user["id"]

    # Cross-tenant bot_id_override must be rejected when pinned to tenant-a
    try:
        asyncio.run(
            OrganizationRepository(settings, load_plugins=False).resolve(
                bot_id_override="bot-2"
            )
        )
    except OrganizationError:
        pass
    else:
        raise AssertionError("cross-tenant bot_id was not rejected under pinned email")


def test_resolver_rejects_ambiguous_bot_selection(monkeypatch):
    monkeypatch.setenv("VOICE_ORGANIZATION_EMAIL", "tenant-a@example.com")
    monkeypatch.delenv("CHATTY_BOT_ID", raising=False)
    supabase = _Supabase()
    supabase.tables["chatty_bots"].append(
        {"id": "bot-1b", "user_id": "owner-1", "name": "Second Tenant A Bot"}
    )

    async def run_db(fn):
        return fn()

    modules = SimpleNamespace(
        supabase=supabase,
        run_db=run_db,
        agent_tools=None,
        doc_rag=None,
        widget_brain=None,
    )
    monkeypatch.setattr(
        "voice_agent_cli.organization.load_chatty_core", lambda _settings: modules
    )

    try:
        asyncio.run(
            OrganizationRepository(
                VoiceSettings.from_env(env_file=""), load_plugins=False
            ).resolve()
        )
    except OrganizationError as exc:
        assert "CHATTY_BOT_ID" in str(exc)
    else:
        raise AssertionError("ambiguous bot selection was not rejected")
