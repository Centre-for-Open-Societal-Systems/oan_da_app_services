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
	for user in (KEBELE_USER, WOREDA_USER_2, WOREDA_USER):
		if frappe.db.exists("DA Hierarchy", user):
			frappe.delete_doc("DA Hierarchy", user, ignore_permissions=True, force=True)
	for user in (KEBELE_USER, WOREDA_USER_2, WOREDA_USER):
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
