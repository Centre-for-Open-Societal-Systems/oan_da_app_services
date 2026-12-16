# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from da_services.services import geo
from da_services.services.utils import permitted_geo_values


class DABroadcastFarmerLog(Document):
	pass


def _limited_levels(user: str) -> list[str]:
	"""The area levels the user's User Permissions limit."""
	if user == "Administrator":
		return []
	return [level for level, doctype in geo.LEVEL_DOCTYPE.items() if permitted_geo_values(user, doctype)]


def permission_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""Frappe's User Permissions also let an empty Link through. Here that is a farmer whose area is
	not known, so a reader limited on a level only gets the rows that fill it."""
	return " and ".join(
		f"coalesce(`tabDA Broadcast Farmer Log`.`{level}`, '') != ''"
		for level in _limited_levels(user or frappe.session.user)
	)


def has_permission(doc, ptype: str | None = None, user: str | None = None, debug: bool = False) -> bool:
	"""The same rule for one record."""
	return all(doc.get(level) for level in _limited_levels(user or frappe.session.user))
