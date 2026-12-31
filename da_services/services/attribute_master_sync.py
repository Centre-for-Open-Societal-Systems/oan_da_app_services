"""Keep the DA Master code-list doctypes (DA Position, ...) in step with Master Data attributes.

Login: the same as the geo sync (``geo_master_sync.MasterDataSource``): the Master Data Sync
account of DA Services Settings signs in through ``sso_login``; its ``access_token`` and
``csrf_token`` go to Master Data. When Master Data refuses the token, the account logs in
again once.

Each entry of ``MASTERS`` maps a Master Data attribute to a doctype. Its values are read with
``POST /attributes/get_attribute_values`` (``{"attribute_id": ...}``, every page), the call
behind ``GET /get_master_data?data_type=attribute&field_name=<attribute_id>``:

- ``value_code`` -> ``<prefix>_code`` (the name), ``value_display`` -> ``<prefix>_name``,
  ``value_id`` -> ``value_id``, ``sort_order`` -> ``sort_order``.

A value Master Data lists is inserted, or updated when its name, value id, sort order or
active flag changed. An active row Master Data no longer lists is made inactive
(``is_active = 0``), never deleted: other records may link to it. A row that comes back is
made active again.

Daily (Scheduled Job Type ``attribute_master_sync.sync_attribute_masters_scheduled``, which
can also be run with Execute), or by hand::

    bench --site <site> execute da_services.services.attribute_master_sync.sync_attribute_masters

A run changes nothing (it rolls back) when the login or a Master Data call fails, or an
attribute lists no values.
"""

from __future__ import annotations

from typing import NamedTuple

import frappe
from frappe.utils import cint, now_datetime

from da_services.integrations.master import MasterDataError
from da_services.integrations.sso import SSOLoginError
from da_services.services.geo_master_sync import GeoSyncError, MasterDataSource

PAGE_SIZE = 500
MAX_PAGES = 50  # a server that ignores current_page must not loop forever


class AttributeMaster(NamedTuple):
	attribute_id: str
	doctype: str
	prefix: str  # fields <prefix>_code (the name) and <prefix>_name


MASTERS = (AttributeMaster("DA_POSITION", "DA Position", "position"),)


class AttributeSyncError(Exception):
	"""The run was refused; nothing was changed."""


# ---------------------------------------------------------------- Master Data source


class AttributeSource(MasterDataSource):
	"""Master Data code lists, read with the Master Data Sync account's SSO tokens."""

	def attribute_values(self, attribute_id: str) -> list[dict]:
		for attempt in (1, 2):
			try:
				return _all_values(self._get_client(), attribute_id)
			except MasterDataError as exc:
				if exc.kind != "unauthorized" or attempt == 2:
					raise
				self._login()  # the token expired: log in again once
		return []


def _all_values(client, attribute_id: str) -> list[dict]:
	"""Every page of one attribute's values, each once (by value_code)."""
	values: list[dict] = []
	seen: set[str] = set()
	for page in range(1, MAX_PAGES + 1):
		rows, pagination = client.get_attribute_values(attribute_id, current_page=page, page_size=PAGE_SIZE)
		fresh = []
		for row in rows:
			code = str(row.get("value_code") or row.get("value_id") or "").strip().upper()
			if not code or code in seen:
				continue
			if row.get("attribute_id") not in (None, attribute_id):
				continue  # Master Data may ignore the attribute filter
			seen.add(code)
			fresh.append(
				{
					"code": code,
					"name": str(row.get("value_display") or code).strip(),
					"value_id": row.get("value_id") or code,
					"sort_order": cint(row.get("sort_order")),
				}
			)
		values.extend(fresh)
		total_pages = pagination.get("number_of_pages")
		if total_pages:
			if page >= int(total_pages):
				return values
		elif len(rows) < PAGE_SIZE or not fresh:
			return values  # short page: the last one; no new rows: current_page is ignored
	raise AttributeSyncError(f"Master Data listed more than {MAX_PAGES} pages of {attribute_id}")


# ---------------------------------------------------------------- sync


def sync_attribute_masters(source: AttributeSource | None = None) -> dict:
	"""Sync every entry of MASTERS; returns ``{doctype: {inserted, updated, unchanged, deactivated}}``.

	Raises AttributeSyncError, GeoSyncError (login settings), MasterDataError or SSOLoginError,
	with nothing changed, when the run is refused (see module doc).
	"""
	source = source or AttributeSource()
	synced_at = now_datetime()
	try:
		counts = {master.doctype: _sync_one(source, master, synced_at) for master in MASTERS}
	except Exception:
		frappe.db.rollback()
		raise
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return counts


def sync_attribute_masters_scheduled() -> None:
	"""Scheduler entry point. Logs the error and fails the job when the run is refused."""
	try:
		counts = sync_attribute_masters()
	except AttributeSyncError, GeoSyncError, MasterDataError, SSOLoginError:
		frappe.log_error(title="Attribute master sync skipped")
		frappe.throw("Attribute master sync skipped")
	frappe.logger("da_services").info({"attribute_master_sync": counts})


def _sync_one(source, master: AttributeMaster, synced_at) -> dict:
	values = source.attribute_values(master.attribute_id)
	if not values:
		raise AttributeSyncError(f"Master Data listed no {master.attribute_id} values; nothing was changed")

	name_field = f"{master.prefix}_name"
	existing = {
		row.name: row
		for row in frappe.get_all(
			master.doctype,
			fields=["name", name_field, "value_id", "sort_order", "is_active"],
			limit_page_length=0,
		)
	}
	counts = {"inserted": 0, "updated": 0, "unchanged": 0, "deactivated": 0}
	seen: set[str] = set()
	for value in values:
		wanted = {
			name_field: value["name"],
			"value_id": value["value_id"],
			"sort_order": value["sort_order"],
			"is_active": 1,
		}
		row = existing.get(value["code"])
		if row is None:
			frappe.get_doc(
				{
					"doctype": master.doctype,
					f"{master.prefix}_code": value["code"],
					**wanted,
					"last_synced_at": synced_at,
				}
			).insert(ignore_permissions=True)
			counts["inserted"] += 1
		else:
			changed = {k: v for k, v in wanted.items() if row.get(k) != v}
			if changed:
				frappe.db.set_value(master.doctype, row.name, {**changed, "last_synced_at": synced_at})
				counts["updated"] += 1
			else:
				counts["unchanged"] += 1
		seen.add(value["code"])

	stale = [name for name, row in existing.items() if row.is_active and name not in seen]
	if stale:
		frappe.db.set_value(
			master.doctype, {"name": ("in", stale)}, {"is_active": 0, "last_synced_at": synced_at}
		)
	counts["deactivated"] = len(stale)
	return counts
