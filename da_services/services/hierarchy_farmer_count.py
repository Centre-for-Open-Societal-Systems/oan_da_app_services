"""Farmer counts from the Farmer Registry: per DA Kebele, then rolled up the DA Hierarchy.

Step 1, ``sync_kebele_farmer_counts``: every active DA Kebele (but the Not Assigned
placeholder) gets ``farmer_count``, the number of farmers the Farmer Registry lists in it. The
registry call is the one behind GET /farmers, ``search_in_a_register``, asked for one row,
filtered by the Kebele's whole chain as display names (``region_name``, ``zone_name``,
``woreda_name``, ``kebele_name``, as GET /farmers sends them: Kebele names repeat across
Woredas); the count is its ``pagination_response.number_of_items``. A Kebele whose call fails
is logged and keeps its old count.

Step 2, ``sync_hierarchy_farmer_counts``: every DA Hierarchy node but the root gets the sum of
the DA Kebele counts of its location, with no registry call: its Kebele's count when the node
has one (not Not Assigned), else the sum over its Woreda's, Zone's or Region's Kebeles, else
over every Kebele.

Login: the Master Data Sync account of DA Services Settings signs in through ``sso_login``
(``services/utils.sync_account_login``, as the geo master sync does). Its ``access_token``
and ``csrf_token`` go to the Farmer Registry. When the registry refuses the token part-way
through a run (it expired), the account logs in again once.

Counts are written without touching ``modified`` and without running the doctype hooks.

One call per Kebele (tens of thousands), so the run is long: the registry connection is kept
open between calls (one ``requests.Session``), and the Kebele counts are committed every
``COMMIT_EVERY`` Kebeles, so a run that stops keeps what it read.

Daily: the Scheduled Job Type ``hierarchy_farmer_count.sync_farmer_counts_scheduled`` (which can
also be run with Execute) only queues ``run_farmer_count_sync`` on the long queue with its own
``JOB_TIMEOUT_SECONDS``, as the scheduler's long-queue limit is too short. By hand::

    bench --site <site> execute da_services.services.hierarchy_farmer_count.sync_farmer_counts
"""

from __future__ import annotations

import frappe
import requests

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT
from da_services.integrations import da_farmer_registry
from da_services.integrations.sso import SSOLoginError, sso_login
from da_services.services import constants as C
from da_services.services import geo, utils

DOCTYPE = "DA Hierarchy"
JOB_TIMEOUT_SECONDS = 4 * 60 * 60
COMMIT_EVERY = 200
KEBELE = "DA Kebele"
# Location field -> (geo doctype, Farmer Registry filter key), as GET /farmers sends them.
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

	def __init__(self, login=sso_login, client_factory=None):
		self._sso_login = login
		self._session = requests.Session()  # one open connection for the whole run
		self._client_factory = client_factory or (
			lambda token, csrf: da_farmer_registry.client_from_settings(token, csrf, session=self._session)
		)
		self._client = None

	def close(self) -> None:
		self._session.close()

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
	"""Step 1 (DA Kebele counts from the registry), then step 2 (DA Hierarchy roll-up).

	Returns ``{"kebeles": {...}, "nodes": {...}}``. Raises FarmerCountSyncError or
	SSOLoginError, with nothing changed, when the account cannot sign in.
	"""
	own_counter = counter is None
	counter = counter or RegistryCounter()
	try:
		kebeles = sync_kebele_farmer_counts(counter)
	finally:
		if own_counter:
			counter.close()
	nodes = sync_hierarchy_farmer_counts()
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return {"kebeles": kebeles, "nodes": nodes}


def sync_kebele_farmer_counts(counter: RegistryCounter) -> dict:
	"""Set ``farmer_count`` on every active DA Kebele but Not Assigned, from the registry.

	Returns ``{"updated", "unchanged", "failed"}`` Kebele counts. Commits every ``COMMIT_EVERY``
	Kebeles, so a run that stops keeps the counts it read.
	"""
	kebeles = frappe.get_all(
		KEBELE,
		filters={"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
		fields=["name", "woreda", "farmer_count"],
		limit_page_length=0,
	)
	chain = _GeoChain()
	counts = {"updated": 0, "unchanged": 0, "failed": 0}
	for done, kebele in enumerate(kebeles, start=1):
		if done % COMMIT_EVERY == 0:
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		filter_by = chain.registry_filter(kebele.name, kebele.woreda)
		try:
			farmers = counter.count(filter_by)
		except da_farmer_registry.FarmerRegistryError:
			frappe.log_error(
				title="DA Kebele farmer count failed",
				message=f"{frappe.get_traceback()}\n{kebele.name}: {filter_by}",
			)
			counts["failed"] += 1
			continue
		if kebele.farmer_count == farmers:
			counts["unchanged"] += 1
			continue
		frappe.db.set_value(KEBELE, kebele.name, "farmer_count", farmers, update_modified=False)
		counts["updated"] += 1
	return counts


def sync_hierarchy_farmer_counts() -> dict:
	"""Set ``farmer_count`` on every DA Hierarchy node but the root from the DA Kebele counts.

	Returns ``{"updated", "unchanged"}`` node counts.
	"""
	totals = _kebele_totals()
	nodes = frappe.get_all(
		DOCTYPE,
		filters={"name": ("!=", ROOT)},
		fields=["name", "farmer_count", *LOCATION_FIELDS],
		limit_page_length=0,
	)
	counts = {"updated": 0, "unchanged": 0}
	for node in nodes:
		farmers = _node_total(node, totals)
		if node.farmer_count == farmers:
			counts["unchanged"] += 1
			continue
		frappe.db.set_value(DOCTYPE, node.name, "farmer_count", farmers, update_modified=False)
		counts["updated"] += 1
	return counts


def sync_farmer_counts_scheduled() -> None:
	"""Scheduler entry point: queue the run as its own long job, one at a time."""
	frappe.enqueue(
		"da_services.services.hierarchy_farmer_count.run_farmer_count_sync",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id="hierarchy_farmer_count.run_farmer_count_sync",
		deduplicate=True,
	)


def run_farmer_count_sync() -> None:
	"""Background job. Logs the error, and fails the job, when the run could not start."""
	try:
		counts = sync_farmer_counts()
	except FarmerCountSyncError, SSOLoginError:
		frappe.log_error(title="DA Hierarchy farmer count sync skipped")
		frappe.throw("DA Hierarchy farmer count sync skipped")
	frappe.logger("da_services").info({"hierarchy_farmer_count": counts})


class _GeoChain:
	"""The Woreda -> Zone -> Region parents and display names, read once per run."""

	def __init__(self):
		self.woredas = {r.name: r for r in frappe.get_all("DA Woreda", fields=["name", "zone"])}
		self.zones = {r.name: r for r in frappe.get_all("DA Zone", fields=["name", "region"])}
		self._names: dict[str, dict[str, str]] = {}

	def registry_filter(self, kebele: str, woreda: str | None) -> dict:
		"""The Farmer Registry filter for one Kebele: its whole chain, top level first."""
		zone = (self.woredas.get(woreda) or {}).get("zone")
		region = (self.zones.get(zone) or {}).get("region")
		filter_by = {}
		for field, code in (("region", region), ("zone", zone), ("woreda", woreda), ("kebele", kebele)):
			if code:
				doctype, filter_key = LOCATION_FIELDS[field]
				filter_by[filter_key] = {"eq": self._name(doctype, code)}
		return filter_by

	def _name(self, doctype: str, code: str) -> str:
		if doctype not in self._names:
			self._names[doctype] = geo.display_names(doctype, frappe.get_all(doctype, pluck="name"))
		return self._names[doctype].get(code) or code


def _kebele_totals() -> dict:
	"""Farmer totals per location from the DA Kebele counts:
	``{"kebele": {...}, "woreda": {...}, "zone": {...}, "region": {...}, "all": int}``."""
	woreda_zone = dict(frappe.get_all("DA Woreda", fields=["name", "zone"], as_list=True))
	zone_region = dict(frappe.get_all("DA Zone", fields=["name", "region"], as_list=True))
	totals: dict = {"kebele": {}, "woreda": {}, "zone": {}, "region": {}, "all": 0}
	for name, woreda, farmers in frappe.get_all(
		KEBELE,
		filters={"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
		fields=["name", "woreda", "farmer_count"],
		as_list=True,
	):
		farmers = farmers or 0
		zone = woreda_zone.get(woreda)
		region = zone_region.get(zone)
		totals["kebele"][name] = farmers
		for level, code in (("woreda", woreda), ("zone", zone), ("region", region)):
			if code:
				totals[level][code] = totals[level].get(code, 0) + farmers
		totals["all"] += farmers
	return totals


def _node_total(node, totals: dict) -> int:
	"""The node's count: its most specific location's total (a Not Assigned Kebele is not a
	place, so its Woreda is used); every Kebele when the node has no location."""
	for field in ("kebele", "woreda", "zone", "region"):
		code = node.get(field)
		if code and not (field == "kebele" and code == C.NOT_ASSIGNED_KEBELE):
			return totals[field].get(code, 0)
	return totals["all"]


# ---------------------------------------------------------------- reads for the APIs


def farmers_by_location(rows: list) -> list[int]:
	"""For each row (anything with ``kebele`` / ``woreda`` / ``region``), the DA Kebele farmer
	count of its Kebele, else the sum over its Woreda's, else its Region's Kebeles; 0 with none.

	Reads only the locations the rows use: one query per level, whatever the number of rows.
	"""
	wanted = {
		level: {r.get(level) for r in rows if r.get(level) and r.get(level) != C.NOT_ASSIGNED_KEBELE}
		for level in ("kebele", "woreda", "region")
	}
	totals = {"kebele": {}, "woreda": {}, "region": {}}
	active = {"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)}
	if wanted["kebele"]:
		totals["kebele"] = dict(
			frappe.get_all(
				KEBELE,
				filters={**active, "name": ("in", list(wanted["kebele"]))},
				fields=["name", "farmer_count"],
				as_list=True,
			)
		)
	woreda_region: dict[str, str] = {}
	if wanted["region"]:
		zones = frappe.get_all(
			"DA Zone", filters={"region": ("in", list(wanted["region"]))}, fields=["name", "region"]
		)
		zone_region = {z.name: z.region for z in zones}
		if zone_region:
			woreda_region = {
				w.name: zone_region[w.zone]
				for w in frappe.get_all(
					"DA Woreda", filters={"zone": ("in", list(zone_region))}, fields=["name", "zone"]
				)
			}
	woredas = wanted["woreda"] | set(woreda_region)
	if woredas:
		for woreda, total in frappe.get_all(
			KEBELE,
			filters={**active, "woreda": ("in", list(woredas))},
			fields=["woreda", {"SUM": "farmer_count", "as": "total"}],
			group_by="woreda",
			order_by="",  # PostgreSQL refuses the DocType's default ORDER BY next to GROUP BY
			as_list=True,
		):
			total = int(total or 0)
			if woreda in wanted["woreda"]:
				totals["woreda"][woreda] = total
			if woreda in woreda_region:
				region = woreda_region[woreda]
				totals["region"][region] = totals["region"].get(region, 0) + total

	out = []
	for r in rows:
		count = 0
		for level in ("kebele", "woreda", "region"):
			code = r.get(level)
			if code and code != C.NOT_ASSIGNED_KEBELE:
				count = int(totals[level].get(code) or 0)
				break
		out.append(count)
	return out
