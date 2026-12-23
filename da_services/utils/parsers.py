"""Small request parsers shared by thin API handlers and services."""

from __future__ import annotations

import datetime

import frappe
from frappe import _
from frappe.utils import get_time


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


def require_text(value, field_name: str) -> str:
	"""Require a non-blank string from the FE and return it trimmed."""
	if not isinstance(value, str) or not value.strip():
		frappe.throw(_("{0} is required.").format(field_name), frappe.ValidationError)
	return value.strip()


def parse_time(value, field_name: str) -> datetime.time:
	"""Parse an ``HH:MM[:SS]`` time; malformed input → ValidationError (not a 500)."""
	try:
		return get_time(value)
	# get_time falls back to parse_timedelta, which raises AttributeError on garbage.
	except ValueError, TypeError, AttributeError:
		frappe.throw(_("{0} {1} is not a valid time.").format(field_name, value), frappe.ValidationError)
