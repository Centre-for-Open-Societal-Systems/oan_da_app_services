"""Keep ``farmer_count`` of every DA Hierarchy node in step with the Farmer Registry.

A node's count is the number of farmers the Farmer Registry lists at its location: the
``region``, ``zone``, ``woreda`` and ``kebele`` set on the node, each sent as its display
name (``region_name`` ... ``kebele_name``, as GET /farmers sends them). The registry call is
the one behind GET /farmers, ``search_in_a_register``, asked for one row; the count is its
``pagination_response.number_of_items``. A node with no location set counts every farmer.
The Not Assigned DA Kebele is a placeholder, not a place, so it is not sent. The root,
All DA Hierarchy, is skipped.

Login: the Master Data Sync account of DA Services Settings signs in through ``sso_login``
(``services/utils.sync_account_login``, as the geo master sync does). Its ``access_token``
and ``csrf_token`` go to the Farmer Registry. When the registry refuses the token part-way
through a run (it expired), the account logs in again once.

Nodes that share a location share one registry call. A location whose call fails is logged
and its nodes keep their old count; the other nodes are still updated. The count is written
without touching ``modified`` and without running the DA Hierarchy hooks.

Daily on the long queue (Scheduled Job Type
``hierarchy_farmer_count.sync_farmer_counts_scheduled``, which can also be run with
Execute), or by hand::

    bench --site <site> execute da_services.services.hierarchy_farmer_count.sync_farmer_counts
"""

from __future__ import annotations

import frappe

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT
from da_services.integrations import da_farmer_registry
from da_services.integrations.sso import SSOLoginError, sso_login
from da_services.services import constants as C
from da_services.services import geo, utils

DOCTYPE = "DA Hierarchy"
# DA Hierarchy field -> (geo doctype, Farmer Registry filter key), as GET /farmers sends them.
LOCATION_FIELDS = {
	"region": ("DA Region", "region_name"),
	"zone": ("DA Zone", "zone_name"),
	"woreda": ("DA Woreda", "woreda_name"),
	"kebele": ("DA Kebele", "kebele_name"),
}


class FarmerCountSyncError(Exception):
	"""The run could not start (settings or login); nothing was changed."""


class RegistryCounter:
	"""Farmer counts from the Farmer Registry, read with the Master Data Sync account's tokens."""

	def __init__(self, login=sso_login, client_factory=da_farmer_registry.client_from_settings):
		self._sso_login = login
		self._client_factory = client_factory
		self._client = None

	def count(self, filter_by: dict) -> int:
		for attempt in (1, 2):
			client = self._get_client()
			try:
				_rows, pagination = client.search_in_a_register(
					current_page=1, page_size=1, filter_by=filter_by
				)
				break
			except da_farmer_registry.FarmerRegistryError as exc:
				if exc.kind != "unauthorized" or attempt == 2:
					raise
				self._client = None  # the token expired mid-run: log in again
		return int((pagination or {}).get("number_of_items") or 0)

	def _get_client(self):
		if self._client is None:
			settings = frappe.get_cached_doc(utils.SETTINGS_DOCTYPE)
			try:
				result = utils.sync_account_login(
					also_required={
						"Farmer Registry Domain": settings.farmer_registry_domain,
						"Farmer Registry Form Register ID": settings.farmer_registry_form_register_id,
					},
					login=self._sso_login,
				)
			except utils.StaffAPIError as exc:
				raise FarmerCountSyncError(f"{exc} for the farmer count sync") from exc
			self._client = self._client_factory(result.access_token, result.csrf_token)
		return self._client


def sync_farmer_counts(counter: RegistryCounter | None = None) -> dict:
	"""Set ``farmer_count`` on every DA Hierarchy node but the root.

	Returns ``{"updated", "unchanged", "failed"}`` node counts. Raises FarmerCountSyncError or
	SSOLoginError, with nothing changed, when the account cannot sign in.
	"""
	counter = counter or RegistryCounter()
	nodes = frappe.get_all(
		DOCTYPE,
		filters={"name": ("!=", ROOT)},
		fields=["name", "farmer_count", *LOCATION_FIELDS],
		limit_page_length=0,
	)
	names = _display_names(nodes)
	by_location: dict[tuple, list] = {}
	for node in nodes:
		by_location.setdefault(_location_key(node, names), []).append(node)

	# frappe.throw(str(by_location.items()))

	counts = {"updated": 0, "unchanged": 0, "failed": 0}
	for key, group in by_location.items():
		try:
			farmers = counter.count({filter_key: {"eq": name} for filter_key, name in key})
		except da_farmer_registry.FarmerRegistryError:
			frappe.log_error(
				title="DA Hierarchy farmer count failed", message=f"{frappe.get_traceback()}\n{key}"
			)
			counts["failed"] += len(group)
			continue
		for node in group:
			if node.farmer_count == farmers:
				counts["unchanged"] += 1
				continue
			frappe.db.set_value(DOCTYPE, node.name, "farmer_count", farmers, update_modified=False)
			counts["updated"] += 1
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return counts


def sync_farmer_counts_scheduled() -> None:
	"""Scheduler entry point. Logs the error when the run could not start."""
	try:
		counts = sync_farmer_counts()
	except FarmerCountSyncError, SSOLoginError:
		frappe.log_error(title="DA Hierarchy farmer count sync skipped")
		frappe.throw("DA Hierarchy farmer count sync skipped")
	frappe.logger("da_services").info({"hierarchy_farmer_count": counts})


def _display_names(nodes: list) -> dict[str, dict[str, str]]:
	"""{geo doctype: {code: display name}} for every location the nodes use."""
	return {
		doctype: geo.display_names(doctype, {node.get(field) for node in nodes})
		for field, (doctype, _key) in LOCATION_FIELDS.items()
	}


def _location_key(node, names: dict) -> tuple:
	"""The node's location as ``((filter key, display name), ...)``, top level first."""
	key = []
	for field, (doctype, filter_key) in LOCATION_FIELDS.items():
		code = node.get(field)
		if not code or (doctype == "DA Kebele" and code == C.NOT_ASSIGNED_KEBELE):
			continue
		key.append((filter_key, names[doctype].get(code) or code))
	return tuple(key)
