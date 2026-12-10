"""Migration ownership: only the migrator alias (schema owner role) may run migrations."""

from __future__ import annotations

from typing import Any

from django.conf import settings


class MigrationOwnerRouter:
    def allow_migrate(self, db: str, app_label: str, **hints: Any) -> bool:
        return db == settings.MIGRATION_DATABASE_ALIAS
