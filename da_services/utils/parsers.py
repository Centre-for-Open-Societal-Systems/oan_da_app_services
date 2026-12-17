"""Small request parsers shared by thin API handlers and services."""

from __future__ import annotations

import frappe
from frappe import _


def require_bool(value, field_name: str) -> bool:
	"""Require an explicit boolean from the FE. Omit / empty → ValidationError."""
	if value is None or value == "":
		frappe.throw(_("{0} is required.").format(field_name), frappe.ValidationError)
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)) and value in (0, 1):
		return bool(value)
	text = str(value).strip().lower()
	if text in ("1", "true", "yes", "on"):
		return True
	if text in ("0", "false", "no", "off"):
		return False
	frappe.throw(_("{0} must be true or false.").format(field_name), frappe.ValidationError)
