# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""The apps that may log in through POST /sso/login, named by the ``X-Client`` request header."""

import frappe
from frappe.model.document import Document

DOCTYPE = "DA Clients"
# Cache key of the enabled clients, read on every login by ``enabled_client``.
CACHE_KEY = "da_enabled_clients"

# The clients every site starts with (patch and install): (name, restrict, description).
DEFAULT_CLIENTS = (
	("DA Web", 0, "The DA portal, in any browser (desktop or mobile)."),
	("DA App", 1, "The DA mobile app (native build). For Development Agents only."),
)


class DAClients(Document):
	def before_naming(self):
		# The name is taken from client_name before validate runs: trim it first.
		self.client_name = (self.client_name or "").strip()

	def validate(self):
		self.client_name = (self.client_name or "").strip()

	def on_update(self):
		_clear_cache()

	def on_trash(self):
		_clear_cache()


def _clear_cache() -> None:
	"""Drop the cached clients now and again once the transaction ends.

	A login running during the save may rebuild the cache from the rows as they were before the
	commit; clearing again after commit (or rollback) makes sure that stale copy does not stay.
	"""
	frappe.cache.delete_value(CACHE_KEY)
	frappe.db.after_commit.add(lambda: frappe.cache.delete_value(CACHE_KEY))
	frappe.db.after_rollback.add(lambda: frappe.cache.delete_value(CACHE_KEY))


def _load_enabled() -> dict[str, dict]:
	"""Enabled clients by lower-cased Client Name: ``{name, restrict_to_development_agents}``."""
	return {
		row.client_name.strip().lower(): {
			"name": row.client_name.strip(),
			"restrict_to_development_agents": bool(row.restrict_to_development_agents),
		}
		for row in frappe.get_all(
			DOCTYPE,
			filters={"enabled": 1},
			fields=["client_name", "restrict_to_development_agents"],
		)
		if row.client_name
	}


def enabled_client(value: str | None) -> dict | None:
	"""The enabled client named ``value`` (case and surrounding spaces ignored); None when none matches."""
	key = (value or "").strip().lower()
	if not key:
		return None
	return frappe.cache.get_value(CACHE_KEY, generator=_load_enabled).get(key)


def ensure_default_clients() -> None:
	"""Create the DEFAULT_CLIENTS that are missing; existing rows (and admins' edits) are left alone.

	Run once, from the patch and from after_install, never on every migrate: a default an admin
	deleted on purpose must stay deleted.
	"""
	for name, restrict, description in DEFAULT_CLIENTS:
		if frappe.db.exists(DOCTYPE, name):
			continue
		frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"client_name": name,
				"enabled": 1,
				"restrict_to_development_agents": restrict,
				"description": description,
			}
		).insert(ignore_permissions=True)
