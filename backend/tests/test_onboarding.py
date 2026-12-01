"""Unit tests for app/routers/onboarding.py's add_lead_column() - verifies safe
custom field normalization for JSONB ``custom_fields`` storage without live DDL.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from app.routers import onboarding


def test_add_lead_column_strips_invalid_characters():
    assert onboarding.add_lead_column("Favorite Color!! 123") == "favorite_color_123"


def test_add_lead_column_has_no_runtime_ddl_psycopg2_dependency():
    assert not hasattr(onboarding, "psycopg2")
    assert onboarding.add_lead_column("company_size") == "company_size"


def test_add_lead_column_skips_reserved_words():
    assert onboarding.add_lead_column("email") is None
    assert onboarding.add_lead_column("custom_fields") is None


def test_add_lead_column_skips_when_name_is_empty_after_sanitization():
    assert onboarding.add_lead_column("!!!???") is None


def test_add_lead_column_records_metadata_when_bot_id_provided():
    fake_table = MagicMock()
    fake_table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
        {"lead_fields": ["industry"]}
    ]
    fake_supabase = MagicMock()
    fake_supabase.table.return_value = fake_table

    with patch.object(onboarding, "supabase", fake_supabase):
        result = onboarding.add_lead_column("Shoe Size", bot_id="bot-123")

    assert result == "shoe_size"
    fake_table.update.assert_called_once_with({"lead_fields": ["industry", "shoe_size"]})


def test_add_lead_column_never_raises_on_db_error():
    fake_supabase = MagicMock()
    fake_supabase.table.side_effect = RuntimeError("db down")
    with patch.object(onboarding, "supabase", fake_supabase):
        assert onboarding.add_lead_column("shoe_size", bot_id="bot-123") == "shoe_size"
