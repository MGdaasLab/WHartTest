"""Initial core relational schema for WHartTest 3.0.

Revision ID: 0001_initial_core_schema
Create Date: 2026-11-18
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0001_initial_core_schema"
down_revision = None


def upgrade_sql() -> str:
    """Return forward-only DDL for the core primary schema (`PLUGIN-ARCHITECTURE.md` §4.6)."""
    return CORE_SCHEMA_DDL
