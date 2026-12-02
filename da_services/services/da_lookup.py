"""Read a DA from the registry (not scoped)."""

import re

import frappe
from frappe import _

from da_services.integrations.da_registry.client import (
	DANotFound,
	DARegistryError,
	DARegistryUnavailable,
	get_client,
)
from da_services.integrations.da_registry.schemas import DAReference
from da_services.services import constants as C

DA_RECORD_ID_PATTERN = re.compile(
	r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def get_da_reference(da_id: str) -> DAReference:
	da_id = (da_id or "").strip()
	if not da_id:
		frappe.throw(_("da_id is required"), frappe.ValidationError)

	try:
		ref = get_client().get_da(da_id)
	except DANotFound:
		frappe.throw(_("DA {0} was not found in the registry.").format(da_id), frappe.DoesNotExistError)
	except DARegistryUnavailable:
		frappe.throw(_("The DA Registry is unavailable. Try again shortly."), frappe.ValidationError)
	return ref


def caller_da_id() -> str | None:
	"""The signed-in user's own readable DA-ID: their User.username, when it holds one."""
	return _readable_da_id(frappe.db.get_value("User", frappe.session.user, "username"))


def normalize_da_id(
	value: str | None, *, fallback_raw: bool = False, allow_registry: bool = True
) -> str | None:
	"""Return the readable DA-ID for a collector value.

	A ``DA-…`` value is uppercased. Anything else is the DA Registry record id that
	``User.da_registry_id`` holds: it is resolved from the local User first (their
	``username``) and, inside a request only, from the DA Registry. ``fallback_raw``
	keeps old read filters matching; writes fail with one stable error instead.
	"""
	if value is None:
		return None
	if not isinstance(value, str):
		if fallback_raw:
			return str(value)
		frappe.throw(_("Could not resolve the collector DA-ID"), frappe.ValidationError)

	raw = value.strip()
	if not raw:
		return None
	if raw.upper().startswith("DA-"):
		return raw.upper()

	if DA_RECORD_ID_PATTERN.fullmatch(raw):
		readable = _local_da_id(raw)
		if not readable and allow_registry and getattr(frappe.local, "request", None):
			readable = _registry_da_id(raw)
		if readable:
			return readable

	if fallback_raw:
		return raw
	frappe.throw(_("Could not resolve the collector DA-ID"), frappe.ValidationError)


def _readable_da_id(value: str | None) -> str | None:
	"""``DA-…`` as stored (IAM lower-cases it); anything else is not a DA-ID."""
	value = (value or "").strip()
	return value.upper() if value.upper().startswith("DA-") else None


def _local_da_id(record_id: str) -> str | None:
	"""The DA-ID of the User whose User.da_registry_id is this record id."""
	return _readable_da_id(frappe.db.get_value("User", {"da_registry_id": record_id}, "username"))


def _registry_da_id(record_id: str) -> str | None:
	"""Resolve a record id over the network; the failure detail is logged, never shown."""
	try:
		ref = get_client().get_da_by_record_id(record_id)
	except DARegistryError as exc:
		frappe.log_error(
			title="DA-ID lookup failed",
			message=f"Could not resolve collector DA Registry record {record_id}: {exc}",
		)
		return None
	return _readable_da_id(ref.da_id)
