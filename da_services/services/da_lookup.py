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


def normalize_da_id(value: str | None, *, fallback_raw: bool = False) -> str | None:
	"""Return the readable DA-ID for a collector value.

	A readable ``DA-…`` value is uppercased; anything else is the DA Registry's own
	record id (the UUID ``User.da_registry_id`` holds) and is resolved through the
	registry. ``fallback_raw`` keeps read filters working when an old value cannot be
	resolved; writes always fail loudly instead of storing it.
	"""
	if value is None:
		return None
	if not isinstance(value, str):
		if fallback_raw:
			return str(value)
		frappe.throw(_("da_id must be a DA-ID or a DA Registry record id."), frappe.ValidationError)

	raw = value.strip()
	if not raw:
		return None
	if raw.upper().startswith("DA-"):
		return raw.upper()

	try:
		ref = get_client().get_da_by_record_id(raw)
	except DARegistryError as exc:
		if fallback_raw:
			return raw
		frappe.throw(
			_("Could not resolve collector DA Registry record {0} to a DA-ID: {1}").format(raw, exc),
			frappe.ValidationError,
		)

	readable = (ref.da_id or "").strip()
	if not readable:
		if fallback_raw:
			return raw
		frappe.throw(_("DA Registry record {0} has no readable DA-ID.").format(raw), frappe.ValidationError)
	return readable
