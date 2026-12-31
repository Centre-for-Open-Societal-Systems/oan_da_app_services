"""Farmer Registry metadata read for DA Services, cached.

The registers of the registry (get_all_registers) change only when the registry
is redeployed, so they are read once an hour.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import frappe

from .client import FarmerRegistryClient

CACHE_PREFIX = "da_services:farmer_registry:intake"
LAYOUT_TTL = 60 * 60


def _cache_key(client: FarmerRegistryClient, *parts: str) -> str:
	return ":".join((CACHE_PREFIX, getattr(client, "base_url", "") or type(client).__name__, *parts))


def _cached(key: str, ttl: int, load: Callable[[], Any]) -> Any:
	value = frappe.cache.get_value(key)
	if value is None:
		value = load()
		frappe.cache.set_value(key, value, expires_in_sec=ttl)
	return value


def clear_cache() -> None:
	"""Drop the cached registers (after the registry is redeployed)."""
	frappe.cache.delete_keys(CACHE_PREFIX)


def load_registers(client: FarmerRegistryClient) -> list[dict]:
	"""Every register of the registry (get_all_registers), cached for an hour."""
	return _cached(_cache_key(client, "registers"), LAYOUT_TTL, client.get_registers)
