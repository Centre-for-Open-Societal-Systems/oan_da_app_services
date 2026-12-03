"""DA Hierarchy farmer_count from the Farmer Registry (services/hierarchy_farmer_count.py)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root
from da_services.integrations.da_farmer_registry import FarmerRegistryError
from da_services.integrations.sso import SSOLoginResult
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
	def __init__(self, counts, fail=()):
		self.counts, self.fail, self.calls = counts, fail, []

	def count(self, filter_by):
		self.calls.append(filter_by)
		if filter_by.get("kebele_name", {}).get("eq") in self.fail:
			raise FarmerRegistryError("down", kind="unavailable")
		# Other nodes already on the site may sit anywhere; they count 0 here.
		return self.counts.get(filter_by.get("kebele_name", {}).get("eq"), 0) if filter_by else 0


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
		patcher.start()
		self.addCleanup(patcher.stop)
		_node(WOREDA_USER, WOREDA, is_group=1)
		_node(WOREDA_USER_2, WOREDA)
		_node(KEBELE_USER, {**WOREDA, "kebele": "ET04-W01-K01"})

	def _count(self, name):
		return frappe.db.get_value("DA Hierarchy", name, "farmer_count")

	def test_counts_by_location_names_and_skips_root(self):
		fake = FakeCounter({None: 40, "Bako 01": 7})
		hierarchy_farmer_count.sync_farmer_counts(fake)

		self.assertEqual(self._count(WOREDA_USER), 40)
		self.assertEqual(self._count(WOREDA_USER_2), 40)
		self.assertEqual(self._count(KEBELE_USER), 7)
		self.assertEqual(self._count(ROOT), 0)
		self.assertIn(WOREDA_FILTER, fake.calls)
		self.assertIn({**WOREDA_FILTER, "kebele_name": {"eq": "Bako 01"}}, fake.calls)
		# Two nodes on the same woreda share one call.
		self.assertEqual(fake.calls.count(WOREDA_FILTER), 1)

	def test_failed_location_keeps_old_count(self):
		frappe.db.set_value("DA Hierarchy", KEBELE_USER, "farmer_count", 3, update_modified=False)
		fake = FakeCounter({None: 40}, fail=("Bako 01",))
		with patch.object(frappe, "log_error"):
			result = hierarchy_farmer_count.sync_farmer_counts(fake)

		self.assertEqual(self._count(KEBELE_USER), 3)
		self.assertEqual(self._count(WOREDA_USER), 40)
		self.assertGreaterEqual(result["failed"], 1)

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
