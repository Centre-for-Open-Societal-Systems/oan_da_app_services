"""Farmer counts: DA Kebele from the Farmer Registry, rolled up the DA Hierarchy
(services/hierarchy_farmer_count.py)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root
from da_services.integrations.da_farmer_registry import FarmerRegistryError
from da_services.integrations.sso import SSOLoginResult
from da_services.services import constants as C
from da_services.services import hierarchy_farmer_count
from da_services.services.hierarchy_farmer_count import RegistryCounter
from da_services.tests.fixtures import ensure_geo_masters

WOREDA_USER = "zztest-fc-woreda@example.com"
WOREDA_USER_2 = "zztest-fc-woreda2@example.com"
KEBELE_USER = "zztest-fc-kebele@example.com"
ZONE_USER = "zztest-fc-zone@example.com"
USERS = (KEBELE_USER, WOREDA_USER_2, WOREDA_USER, ZONE_USER)  # leaves first
WOREDA = {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01"}
WOREDA_FILTER = {
	"region_name": {"eq": "Oromia"},
	"zone_name": {"eq": "West Shewa"},
	"woreda_name": {"eq": "Bako Tibe"},
}


class FakeCounter:
	"""Counts by Kebele name; any other Kebele on the site counts 0."""

	def __init__(self, counts, fail=()):
		self.counts, self.fail, self.calls = counts, fail, []

	def close(self):
		pass

	def count(self, filter_by):
		self.calls.append(filter_by)
		kebele = filter_by.get("kebele_name", {}).get("eq")
		if kebele in self.fail:
			raise FarmerRegistryError("down", kind="unavailable")
		return self.counts.get(kebele, 0)


def _node(user, location, is_group=0):
	if not frappe.db.exists("User", user):
		frappe.get_doc({"doctype": "User", "email": user, "first_name": user.split("@")[0]}).insert(
			ignore_permissions=True
		)
	frappe.get_doc({"doctype": "DA Hierarchy", "user": user, "is_group": is_group, **location}).insert(
		ignore_permissions=True
	)


def _cleanup():
	"""Remove only this module's nodes and users (leaves first)."""
	for user in USERS:
		if frappe.db.exists("DA Hierarchy", user):
			frappe.delete_doc("DA Hierarchy", user, ignore_permissions=True, force=True)
	for user in USERS:
		if frappe.db.exists("User", user):
			frappe.delete_doc("User", user, ignore_permissions=True, force=True)


class TestHierarchyFarmerCount(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		ensure_root()
		_cleanup()
		self.addCleanup(_cleanup)
		# The sync commits; keep the test's rows inside the test's transaction.
		patcher = patch.object(frappe.db, "commit")
		self.commit = patcher.start()
		self.addCleanup(patcher.stop)
		_node(WOREDA_USER, WOREDA, is_group=1)
		_node(WOREDA_USER_2, WOREDA)
		_node(KEBELE_USER, {**WOREDA, "kebele": "ET04-W01-K01"})
		frappe.cache.delete_value(hierarchy_farmer_count.TOKEN_CACHE_KEY)
		self.addCleanup(frappe.cache.delete_value, hierarchy_farmer_count.TOKEN_CACHE_KEY)

	def _count(self, name):
		return frappe.db.get_value("DA Hierarchy", name, "farmer_count")

	def _kebele_count(self, name):
		return frappe.db.get_value("DA Kebele", name, "farmer_count")

	def test_kebeles_are_counted_by_their_whole_chain(self):
		fake = FakeCounter({"Bako 01": 7, "Bako 02": 5})
		result = hierarchy_farmer_count.sync_farmer_counts(fake)

		self.assertEqual((self._kebele_count("ET04-W01-K01"), self._kebele_count("ET04-W01-K02")), (7, 5))
		self.assertEqual(self._kebele_count("ET04-W01-K03"), 0)
		self.assertIn({**WOREDA_FILTER, "kebele_name": {"eq": "Bako 01"}}, fake.calls)
		# One call per Kebele, never for a Woreda or the Not Assigned placeholder.
		self.assertTrue(all("kebele_name" in call for call in fake.calls))
		self.assertNotIn({"kebele_name": {"eq": "Not Assigned"}}, fake.calls)
		self.assertEqual(result["kebeles"]["failed"], 0)

	def test_nodes_sum_the_kebele_counts_of_their_location(self):
		hierarchy_farmer_count.sync_farmer_counts(FakeCounter({"Bako 01": 7, "Bako 02": 5}))

		self.assertEqual(self._count(KEBELE_USER), 7)  # its Kebele
		self.assertEqual(self._count(WOREDA_USER), 12)  # the Woreda's Kebeles
		self.assertEqual(self._count(WOREDA_USER_2), 12)
		self.assertEqual(self._count(ROOT), 0)  # the root is skipped

		# A Not Assigned Kebele is not a place: the node counts its Woreda.
		frappe.db.set_value("DA Hierarchy", KEBELE_USER, "kebele", C.NOT_ASSIGNED_KEBELE)
		hierarchy_farmer_count.sync_hierarchy_farmer_counts()
		self.assertEqual(self._count(KEBELE_USER), 12)

	def test_failed_kebele_keeps_its_old_count_and_the_rest_go_on(self):
		frappe.db.set_value("DA Kebele", "ET04-W01-K01", "farmer_count", 3, update_modified=False)
		fake = FakeCounter({"Bako 02": 5}, fail=("Bako 01",))
		with patch.object(frappe, "log_error"):
			result = hierarchy_farmer_count.sync_farmer_counts(fake)

		self.assertEqual((self._kebele_count("ET04-W01-K01"), self._kebele_count("ET04-W01-K02")), (3, 5))
		self.assertEqual(result["kebeles"]["failed"], 1)
		self.assertEqual(self._count(KEBELE_USER), 3)  # the old Kebele count
		self.assertEqual(self._count(WOREDA_USER), 8)

	def test_the_scheduler_only_queues_the_run_as_its_own_long_job(self):
		"""The scheduler's long-queue limit (1500 s) is too short for one call per Kebele."""
		with (
			patch.object(hierarchy_farmer_count.frappe, "enqueue") as enqueue,
			patch.object(hierarchy_farmer_count, "sync_farmer_counts") as run,
		):
			hierarchy_farmer_count.sync_farmer_counts_scheduled()
		run.assert_not_called()
		self.assertEqual(
			enqueue.call_args.args[0], "da_services.services.hierarchy_farmer_count.run_farmer_count_sync"
		)
		self.assertEqual(
			(enqueue.call_args.kwargs["queue"], enqueue.call_args.kwargs["timeout"]),
			("long", hierarchy_farmer_count.JOB_TIMEOUT_SECONDS),
		)
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])

	def _run(self, woredas):
		"""A run in Redis, as the dispatcher starts one; its keys are removed after the test."""
		run_id = frappe.generate_hash(length=12)
		hierarchy_farmer_count._start_run(run_id, woredas)
		self.addCleanup(
			frappe.cache.delete,
			hierarchy_farmer_count._run_key(run_id, "todo"),
			hierarchy_farmer_count._run_key(run_id, "pending"),
		)
		return run_id

	def _pending(self, run_id):
		value = frappe.cache.get(hierarchy_farmer_count._run_key(run_id, "pending"))
		return None if value is None else int(value)

	def test_dispatcher_signs_in_once_and_starts_capped_woreda_jobs(self):
		with (
			patch.object(hierarchy_farmer_count.RegistryCounter, "sign_in") as sign_in,
			patch.object(hierarchy_farmer_count.frappe, "enqueue", return_value=object()) as enqueue,
			patch.object(hierarchy_farmer_count, "MAX_PARALLEL_WOREDA_JOBS", 1),
			patch.object(
				hierarchy_farmer_count, "_start_run", wraps=hierarchy_farmer_count._start_run
			) as start,
		):
			hierarchy_farmer_count.run_farmer_count_sync()

		sign_in.assert_called_once()
		run_id, woredas = start.call_args.args
		self.addCleanup(
			frappe.cache.delete,
			hierarchy_farmer_count._run_key(run_id, "todo"),
			hierarchy_farmer_count._run_key(run_id, "pending"),
		)
		self.assertIn("ET04-W01", woredas)
		self.assertNotIn("ET04-W02", woredas)  # no Kebeles: no job
		self.assertEqual(enqueue.call_count, 1)  # capped; each job queues the next
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(enqueue.call_args.args[0], hierarchy_farmer_count.WOREDA_JOB)
		self.assertEqual((kwargs["queue"], kwargs["woreda"], kwargs["run_id"]), ("long", woredas[0], run_id))
		self.assertEqual(kwargs["job_id"], f"hierarchy_farmer_count.woreda.{woredas[0]}")
		self.assertTrue(kwargs["deduplicate"])
		self.assertEqual(self._pending(run_id), len(woredas))
		todo = frappe.cache.lrange(hierarchy_farmer_count._run_name(run_id, "todo"), 0, -1)
		self.assertEqual([w.decode() for w in todo], woredas[1:])

	def test_woreda_job_counts_its_kebeles_and_nodes_then_queues_the_next(self):
		_node(ZONE_USER, {"region": "ET04", "zone": "ET04-Z01"})
		run_id = self._run(["ET04-W01", "ET03-W02"])
		# The dispatcher already popped ET04-W01 to queue its job.
		frappe.cache.lpop(hierarchy_farmer_count._run_name(run_id, "todo"))
		fake = FakeCounter({"Bako 01": 7, "Bako 02": 5, "Ankober 01": 9})
		with (
			patch.object(hierarchy_farmer_count, "RegistryCounter", return_value=fake),
			patch.object(hierarchy_farmer_count.frappe, "enqueue", return_value=object()) as enqueue,
		):
			hierarchy_farmer_count.run_woreda_farmer_count("ET04-W01", run_id)

		# Only this Woreda's Kebeles were asked for.
		self.assertTrue(fake.calls)
		self.assertTrue(all(call["woreda_name"] == {"eq": "Bako Tibe"} for call in fake.calls))
		self.assertEqual((self._count(KEBELE_USER), self._count(WOREDA_USER)), (7, 12))
		self.assertEqual(self._count(ZONE_USER), 0)  # the full roll-up waits for the last Woreda
		self.assertEqual(enqueue.call_args.kwargs["woreda"], "ET03-W02")
		self.assertEqual(self._pending(run_id), 1)

	def test_last_woreda_job_runs_the_full_roll_up_even_when_it_fails(self):
		_node(ZONE_USER, {"region": "ET04", "zone": "ET04-Z01"})
		frappe.db.set_value("DA Kebele", "ET04-W01-K01", "farmer_count", 4, update_modified=False)
		run_id = self._run(["ET03-W02"])
		frappe.cache.lpop(hierarchy_farmer_count._run_name(run_id, "todo"))

		class Broken(FakeCounter):
			def count(self, filter_by):
				raise hierarchy_farmer_count.FarmerCountSyncError("no login")

		with (
			patch.object(hierarchy_farmer_count, "RegistryCounter", return_value=Broken({})),
			patch.object(frappe, "log_error") as log_error,
		):
			hierarchy_farmer_count.run_woreda_farmer_count("ET03-W02", run_id)

		log_error.assert_called_once()
		self.assertIsNone(self._pending(run_id))  # the run is over and its keys are gone
		self.assertGreaterEqual(self._count(ZONE_USER), 4)  # rolled up from the stored counts

	def test_a_woreda_still_queued_from_an_earlier_run_counts_as_done(self):
		run_id = self._run(["ET04-W01", "ET03-W02"])
		with patch.object(hierarchy_farmer_count.frappe, "enqueue", side_effect=[None, object()]) as enqueue:
			hierarchy_farmer_count._enqueue_next_woreda(run_id)
		self.assertEqual(enqueue.call_count, 2)
		self.assertEqual(enqueue.call_args.kwargs["woreda"], "ET03-W02")
		self.assertEqual(self._pending(run_id), 1)

	def test_kebele_counts_are_committed_as_the_run_goes(self):
		"""A run that stops keeps the counts it read."""
		with patch.object(hierarchy_farmer_count, "COMMIT_EVERY", 2):
			hierarchy_farmer_count.sync_kebele_farmer_counts(FakeCounter({"Bako 01": 7}))
		kebeles = frappe.db.count("DA Kebele", {"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)})
		self.assertEqual(self.commit.call_count, kebeles // 2)

	def test_counter_logs_in_with_master_sync_account_and_retries_once(self):
		tokens = SSOLoginResult(access_token="tok", csrf_token="csrf", user={})
		clients = []

		class Client:
			def __init__(self, token, csrf):
				self.token, self.csrf, self.calls = token, csrf, 0
				clients.append(self)

			def search_in_a_register(self, **kwargs):
				self.calls += 1
				if len(clients) == 1:
					raise FarmerRegistryError("expired", kind="unauthorized")
				return [], {"number_of_items": 12}

		with patch.object(hierarchy_farmer_count.utils, "sync_account_login", return_value=tokens) as login:
			count = RegistryCounter(client_factory=Client).count(WOREDA_FILTER)

		self.assertEqual(count, 12)
		self.assertEqual(login.call_count, 2)
		self.assertEqual((clients[-1].token, clients[-1].csrf), ("tok", "csrf"))

		# Another job's counter reuses the shared tokens: no new login.
		with patch.object(hierarchy_farmer_count.utils, "sync_account_login") as login:
			RegistryCounter(client_factory=Client).count(WOREDA_FILTER)
		login.assert_not_called()
