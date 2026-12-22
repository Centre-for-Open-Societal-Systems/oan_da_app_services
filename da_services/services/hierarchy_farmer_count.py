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
and ``csrf_token`` go to the Farmer Registry, and are shared by every job of a run through
``frappe.cache`` (``TOKEN_CACHE_KEY``, ``TOKEN_TTL_SECONDS``). When the registry refuses the
token (it expired), the job logs in again once and refreshes the shared tokens.

Counts are written without touching ``modified`` and without running the doctype hooks.

Daily, one job per Woreda: the Scheduled Job Type
``hierarchy_farmer_count.sync_farmer_counts_scheduled`` (which can also be run with Execute)
only queues ``run_farmer_count_sync`` on the long queue. That dispatcher signs in once, puts
every Woreda with active Kebeles in a Redis list and starts ``MAX_PARALLEL_WOREDA_JOBS``
``run_woreda_farmer_count`` jobs. Each one counts its Woreda's Kebeles (one registry call per
Kebele), sets the nodes of that Woreda and its Kebeles, then queues the next Woreda of the
list: at most ``MAX_PARALLEL_WOREDA_JOBS`` run at once, which spares the registry and keeps
the long queue under Frappe's ``max_queued_jobs``. A Redis counter of the Woredas left tells
the last job to run the full DA Hierarchy roll-up (Zone, Region and no-location nodes).

A Woreda job that fails still counts as done. A worker killed mid-job never counts down: that
day's full roll-up is skipped (Woreda and Kebele nodes are current) and the next run fixes it.
The run's Redis keys expire after ``RUN_TTL_SECONDS``.

By hand, in one process (all Kebeles, then the full roll-up)::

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
JOB_TIMEOUT_SECONDS = 30 * 60  # the dispatcher
WOREDA_JOB_TIMEOUT_SECONDS = 60 * 60
MAX_PARALLEL_WOREDA_JOBS = 20
RUN_TTL_SECONDS = 24 * 60 * 60
TOKEN_TTL_SECONDS = 30 * 60
TOKEN_CACHE_KEY = "hierarchy_farmer_count:registry_tokens"
COMMIT_EVERY = 200
KEBELE = "DA Kebele"
WOREDA_JOB = "da_services.services.hierarchy_farmer_count.run_woreda_farmer_count"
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
	"""Farmer counts from the Farmer Registry, read with the Master Data Sync account's tokens.

	The tokens are shared through ``frappe.cache`` by every counter (every Woreda job)."""

	def __init__(self, login=sso_login, client_factory=None):
		self._sso_login = login
		self._session = requests.Session()  # one open connection for the whole job
		self._client_factory = client_factory or (
			lambda token, csrf: da_farmer_registry.client_from_settings(token, csrf, session=self._session)
		)
		self._client = None
		self._tokens = None

	def close(self) -> None:
		self._session.close()

	def sign_in(self) -> None:
		"""Make sure shared tokens exist (logs in when none are cached)."""
		self._get_client()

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
				self._drop_tokens()  # the token expired mid-run: log in again
		return int((pagination or {}).get("number_of_items") or 0)

	def _get_client(self):
		if self._client is None:
			tokens = frappe.cache.get_value(TOKEN_CACHE_KEY, expires=True, use_local_cache=False)
			if not tokens:
				tokens = self._login()
				frappe.cache.set_value(TOKEN_CACHE_KEY, tokens, expires_in_sec=TOKEN_TTL_SECONDS)
			self._tokens = tokens
			self._client = self._client_factory(*tokens)
		return self._client

	def _login(self) -> tuple[str, str]:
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
		return (result.access_token, result.csrf_token)

	def _drop_tokens(self) -> None:
		"""Forget the refused tokens; the shared ones only if no other job has refreshed them."""
		if frappe.cache.get_value(TOKEN_CACHE_KEY, expires=True, use_local_cache=False) == self._tokens:
			frappe.cache.delete_value(TOKEN_CACHE_KEY)
		self._client = self._tokens = None


def sync_farmer_counts(counter: RegistryCounter | None = None) -> dict:
	"""By hand, in one process: step 1 for every Kebele, then step 2 for every node.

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


def sync_kebele_farmer_counts(counter: RegistryCounter, woreda: str | None = None) -> dict:
	"""Set ``farmer_count`` on every active DA Kebele but Not Assigned (of ``woreda`` when
	given), from the registry.

	Returns ``{"updated", "unchanged", "failed"}`` Kebele counts. Commits every ``COMMIT_EVERY``
	Kebeles, so a run that stops keeps the counts it read.
	"""
	filters = _active_kebeles()
	if woreda:
		filters["woreda"] = woreda
	kebeles = frappe.get_all(
		KEBELE,
		filters=filters,
		fields=["name", "woreda", "farmer_count"],
		order_by="name",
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


def sync_hierarchy_farmer_counts(woreda: str | None = None) -> dict:
	"""Set ``farmer_count`` on every DA Hierarchy node but the root from the DA Kebele counts;
	with ``woreda``, only on the nodes of that Woreda (its own and its Kebeles' nodes).

	Returns ``{"updated", "unchanged"}`` node counts.
	"""
	totals = _kebele_totals(woreda)
	filters = {"name": ("!=", ROOT)}
	if woreda:
		filters["woreda"] = woreda
	nodes = frappe.get_all(
		DOCTYPE,
		filters=filters,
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


# ---------------------------------------------------------------- daily: one job per Woreda


def sync_farmer_counts_scheduled() -> None:
	"""Scheduler entry point: queue the dispatcher on the long queue, one at a time."""
	frappe.enqueue(
		"da_services.services.hierarchy_farmer_count.run_farmer_count_sync",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id="hierarchy_farmer_count.run_farmer_count_sync",
		deduplicate=True,
	)


def run_farmer_count_sync() -> None:
	"""Dispatcher job: sign in once, list the Woredas, start the first Woreda jobs.

	Logs the error, and fails the job, when the run could not start.
	"""
	counter = RegistryCounter()
	try:
		counter.sign_in()  # fail fast, and share the tokens with the Woreda jobs
	except FarmerCountSyncError, SSOLoginError:
		frappe.log_error(title="DA Hierarchy farmer count sync skipped")
		frappe.throw("DA Hierarchy farmer count sync skipped")
	finally:
		counter.close()

	woredas = _woredas_to_count()
	run_id = frappe.generate_hash(length=12)
	if not woredas:
		_finish_run(run_id)
		return
	_start_run(run_id, woredas)
	for _ in range(min(MAX_PARALLEL_WOREDA_JOBS, len(woredas))):
		_enqueue_next_woreda(run_id)
	frappe.logger("da_services").info({"hierarchy_farmer_count": {"run_id": run_id, "woredas": len(woredas)}})


def run_woreda_farmer_count(woreda: str, run_id: str) -> None:
	"""Woreda job: its Kebeles from the registry, then its nodes; then the next Woreda of the
	run. The last Woreda of the run also runs the full roll-up."""
	counter = RegistryCounter()
	try:
		kebeles = sync_kebele_farmer_counts(counter, woreda=woreda)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		nodes = sync_hierarchy_farmer_counts(woreda=woreda)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.logger("da_services").info(
			{"hierarchy_farmer_count": {"woreda": woreda, "kebeles": kebeles, "nodes": nodes}}
		)
	except Exception:
		frappe.log_error(title="DA Woreda farmer count failed", message=f"{frappe.get_traceback()}\n{woreda}")
	finally:
		counter.close()
		try:
			_enqueue_next_woreda(run_id)
		finally:
			_woreda_done(run_id)


def _woredas_to_count() -> list[str]:
	"""Every Woreda that has an active Kebele but Not Assigned, in a stable order."""
	return [
		woreda
		for woreda in frappe.get_all(
			KEBELE,
			filters={**_active_kebeles(), "woreda": ("is", "set")},
			pluck="woreda",
			distinct=True,
			order_by="woreda",
		)
		if woreda
	]


def _run_name(run_id: str, part: str) -> str:
	"""The run's Redis key as RedisWrapper's own list methods (``lpop``, ``lrange``) take it:
	they add the site prefix themselves."""
	return f"hierarchy_farmer_count:{run_id}:{part}"


def _run_key(run_id: str, part: str) -> bytes:
	"""The run's Redis key with the site prefix, for the plain redis calls (pipeline, ``set``,
	``decr``, ``delete``)."""
	return frappe.cache.make_key(_run_name(run_id, part))


def _start_run(run_id: str, woredas: list[str]) -> None:
	"""The run's Woreda list (still to queue) and its counter (still to finish), in Redis."""
	todo, pending = _run_key(run_id, "todo"), _run_key(run_id, "pending")
	pipe = frappe.cache.pipeline()
	pipe.rpush(todo, *woredas)
	pipe.expire(todo, RUN_TTL_SECONDS)
	pipe.set(pending, len(woredas), ex=RUN_TTL_SECONDS)
	pipe.execute()


def _enqueue_next_woreda(run_id: str) -> None:
	"""Queue the next Woreda of the run. A Woreda whose job is still queued from an earlier run
	(deduplicated) counts as done here, and the one after it is queued instead."""
	while woreda := frappe.cache.lpop(_run_name(run_id, "todo")):
		woreda = woreda.decode() if isinstance(woreda, bytes) else woreda
		job = frappe.enqueue(
			WOREDA_JOB,
			queue="long",
			timeout=WOREDA_JOB_TIMEOUT_SECONDS,
			job_id=f"hierarchy_farmer_count.woreda.{woreda}",
			deduplicate=True,
			woreda=woreda,
			run_id=run_id,
		)
		if job is not None:
			return
		_woreda_done(run_id)


def _woreda_done(run_id: str) -> None:
	"""Count one Woreda of the run down; the last one runs the full roll-up."""
	pending = _run_key(run_id, "pending")
	remaining = frappe.cache.decr(pending)
	if remaining < 0:  # the run's keys expired: nothing left to track
		frappe.cache.delete(pending)
	elif remaining == 0:
		frappe.cache.delete(pending, _run_key(run_id, "todo"))
		_finish_run(run_id)


def _finish_run(run_id: str) -> None:
	"""The full DA Hierarchy roll-up (Zone, Region and no-location nodes too)."""
	nodes = sync_hierarchy_farmer_counts()
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	frappe.logger("da_services").info({"hierarchy_farmer_count": {"run_id": run_id, "nodes": nodes}})


def _active_kebeles() -> dict:
	return {"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)}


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


def _kebele_totals(woreda: str | None = None) -> dict:
	"""Farmer totals per location from the DA Kebele counts (of ``woreda`` when given):
	``{"kebele": {...}, "woreda": {...}, "zone": {...}, "region": {...}, "all": int}``."""
	woreda_zone = dict(frappe.get_all("DA Woreda", fields=["name", "zone"], as_list=True))
	zone_region = dict(frappe.get_all("DA Zone", fields=["name", "region"], as_list=True))
	totals: dict = {"kebele": {}, "woreda": {}, "zone": {}, "region": {}, "all": 0}
	filters = _active_kebeles()
	if woreda:
		filters["woreda"] = woreda
	for name, kebele_woreda, farmers in frappe.get_all(
		KEBELE,
		filters=filters,
		fields=["name", "woreda", "farmer_count"],
		as_list=True,
	):
		farmers = farmers or 0
		zone = woreda_zone.get(kebele_woreda)
		region = zone_region.get(zone)
		totals["kebele"][name] = farmers
		for level, code in (("woreda", kebele_woreda), ("zone", zone), ("region", region)):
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
