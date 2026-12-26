"""Entity naming across tenants."""
from __future__ import annotations

from typing import Optional

TENANT_NAME_SEP = " @"   # "caddy @user:alice": the entity of a tenant whose plain name another tenant already owns


def tenant_entity_name(name: str, tenant_id: Optional[str]) -> str:
    return f"{name}{TENANT_NAME_SEP}{tenant_id}"


def plain_entity_name(name: str) -> str:
    """Display name without the tenant qualifier."""
    return name.split(TENANT_NAME_SEP, 1)[0] if TENANT_NAME_SEP in name else name
