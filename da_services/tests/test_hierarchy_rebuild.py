"""Daily DA Hierarchy sync from the DA Registry (services/hierarchy_rebuild.py).

No registry call leaves the box: chunks read through a stub reader, and the run's jobs are
run in place of being queued. Each test makes its own Users and nodes and removes only those.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.nestedset import rebuild_tree

from da_services.integrations.sso import SSOLoginResult
from da_services.services import da_registry_assignment_sync as sync
from da_services.services import hierarchy_rebuild as rebuild
from da_services.services import utils
from da_services.services.utils import StaffAPIError
from da_services.tests.fixtures import ensure_geo_masters

TAG = "hrsync"
ROOT = "All DA Hierarchy"
RECORD = {"region_code": "ET04", "zone_code": "ET04-Z01", "woreda_code": "ET04-W01"}


def _cleanup():
	frappe.set_user("Administrator")
	users = frappe.get_all("User", filters={"name": ("like", f"{TAG}-%")}, pluck="name")
	if users:
		for node in frappe.get_all(
			sync.HIERARCHY, filters={"user": ("in", users)}, pluck="name", order_by="lft desc"
		):
			frappe.delete_doc(sync.HIERARCHY, node, force=True, ignore_permissions=True)
		for dt in (sync.RBAC, sync.KEBELE_ASSIGNMENT, "User Permission"):
			frappe.db.delete(dt, {"user": ("in", users)})
		for user in users:
			frappe.delete_doc("User", user, force=True, ignore_permissions=True)


class StubReader:
	"""``read_many`` answered from ``records`` ({record id: record}); other ids fail."""

	def __init__(self, records):
		self.records = records

	def sign_in(self):
		pass

	def read_many(self, record_ids):
		found, failed = {}, {}
		for user, record_id in record_ids.items():
			if record_id in self.records:
				found[user] = self.records[record_id]
			else:
				failed[user] = "StaffAPIError('not found')"
		return found, failed


class TestHierarchyRebuild(IntegrationTestCase):
	def setUp(self):
		_cleanup()
		ensure_geo_masters()
		self.addCleanup(_cleanup)

	def _user(self, n, username=None, node=True, **record):
		"""A User with DA Registry ID ``{TAG}-rid-{n}``; with a node synced from ``record``."""
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"{TAG}-{n}@da-test.local",
				"first_name": f"{TAG}{n}",
				"username": username,
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("User", doc.name, "da_registry_id", f"{TAG}-rid-{n}")
		if node:
			sync.sync_user_assignments(doc.name, f"{TAG}-rid-{n}", fetch=lambda _id: {**RECORD, **record})
		return doc.name

	def _users(self, *names):
		return frappe.get_all(
			"User", filters={"name": ("in", names)}, fields=["name", "da_registry_id"], order_by="name asc"
		)

	def _perms(self, user):
		return set(
			frappe.get_all("User Permission", filters={"user": user, "allow": "User"}, pluck="for_value")
		)

	def test_a_chunk_writes_only_what_changed(self):
		same = self._user(1, mobile_number="0911")
		moved = self._user(2, mobile_number="0911")
		gone = self._user(3)
		new = self._user(4, node=False)
		records = {
			f"{TAG}-rid-1": {**RECORD, "mobile_number": "0911"},
			f"{TAG}-rid-2": {**RECORD, "mobile_number": "0922", "record_status": "INACTIVE"},
			f"{TAG}-rid-4": {**RECORD, "kebele_code": "ET04-W01-K01"},
		}
		before = frappe.db.get_value(sync.HIERARCHY, same, "modified")
		with patch.object(frappe, "log_error") as log_error:
			stats = rebuild.sync_chunk(self._users(same, moved, gone, new), reader=StubReader(records))

		self.assertEqual(stats, {"read": 3, "updated": 1, "created": 1, "unchanged": 1, "failed": 1})
		self.assertEqual(frappe.db.get_value(sync.HIERARCHY, same, "modified"), before)  # not written
		self.assertEqual(
			frappe.db.get_value(sync.HIERARCHY, moved, ["mobile_number", "status"]), ("0922", "Inactive")
		)
		self.assertEqual(self._perms(moved), {moved})  # resynced: Inactive sees only themselves
		self.assertEqual(frappe.db.get_value(sync.HIERARCHY, new, "kebele"), "ET04-W01-K01")
		log_error.assert_called_once()
		self.assertIn(gone, log_error.call_args.kwargs["message"])

	def test_relink_moves_nodes_and_keeps_the_nested_set_valid(self):
		boss = self._user(1, username=f"{TAG}boss")
		da = self._user(2, reports_to=f"{TAG}boss")
		lost = self._user(3, reports_to=f"{TAG}nobody")
		# As before Reports To was kept: the DA under the root.
		frappe.db.set_value(sync.HIERARCHY, da, "parent_da_hierarchy", ROOT)
		rebuild_tree(sync.HIERARCHY)

		with patch.object(frappe.db, "commit"), patch.object(frappe, "log_error"):
			out = rebuild.relink_from_reports_to()
		self.assertGreaterEqual(out["moved"], 1)
		self.assertGreaterEqual(out["unresolved"], 1)
		self.assertEqual(frappe.db.get_value(sync.HIERARCHY, da, "parent_da_hierarchy"), boss)
		self.assertEqual(frappe.db.get_value(sync.HIERARCHY, lost, "parent_da_hierarchy"), ROOT)
		self.assertEqual(self._perms(boss), {boss, da})

		self._assert_valid_nested_set()

	def _assert_valid_nested_set(self):
		"""1 .. 2n used once each; every node inside its parent; lft < rgt."""
		rows = {
			n.name: n
			for n in frappe.get_all(sync.HIERARCHY, fields=["name", "lft", "rgt", "parent_da_hierarchy"])
		}
		numbers = sorted([n.lft for n in rows.values()] + [n.rgt for n in rows.values()])
		self.assertEqual(numbers, list(range(1, 2 * len(rows) + 1)))
		for n in rows.values():
			self.assertLess(n.lft, n.rgt)
			if n.parent_da_hierarchy:
				p = rows[n.parent_da_hierarchy]
				self.assertTrue(p.lft < n.lft and n.rgt < p.rgt, n.name)

	def test_a_run_goes_through_every_chunk_then_relinks_once(self):
		boss = self._user(1, username=f"{TAG}boss")
		da = self._user(2, reports_to=f"{TAG}boss")
		frappe.db.set_value(sync.HIERARCHY, da, "parent_da_hierarchy", ROOT)
		rebuild_tree(sync.HIERARCHY)
		other = self._user(3, mobile_number="0911")
		records = {
			f"{TAG}-rid-1": RECORD,
			f"{TAG}-rid-2": {**RECORD, "reports_to": f"{TAG}boss"},
			f"{TAG}-rid-3": {**RECORD, "mobile_number": "0933"},
		}
		names = sorted([boss, da, other])

		def run_now(method, **kwargs):
			for key in ("queue", "timeout", "job_id", "deduplicate", "enqueue_after_commit"):
				kwargs.pop(key, None)
			frappe.get_attr(method)(**kwargs)
			return object()

		chunks = [f"{n}{rebuild.CHUNK_SEPARATOR}{n}" for n in names]  # one User per chunk
		with (
			patch.object(rebuild, "_chunks", return_value=chunks),
			patch.object(rebuild, "RegistryReader", return_value=StubReader(records)),
			patch.object(rebuild.frappe, "enqueue", side_effect=run_now),
			patch.object(rebuild, "finish_run", wraps=rebuild.finish_run) as finish,
			patch.object(frappe.db, "commit"),
			patch.object(frappe, "log_error"),
		):
			rebuild.run_hierarchy_sync()

		finish.assert_called_once()
		self.assertEqual(frappe.db.get_value(sync.HIERARCHY, da, "parent_da_hierarchy"), boss)
		self.assertEqual(frappe.db.get_value(sync.HIERARCHY, other, "mobile_number"), "0933")

	def test_the_reader_signs_in_once_and_again_only_after_a_refusal(self):
		frappe.cache.delete_value(rebuild.TOKEN_CACHE_KEY)
		self.addCleanup(frappe.cache.delete_value, rebuild.TOKEN_CACHE_KEY)
		logins = []

		def login(**_kwargs):
			logins.append(1)
			return SSOLoginResult(access_token=f"tok{len(logins)}", csrf_token="csrf", user={})

		seen = []

		def post(_url, payload, *, tokens, **_kwargs):
			record_id = payload["subject_record_id"]
			seen.append((record_id, tokens.access_token))
			if record_id == "r1" and tokens.access_token == "tok1":
				raise StaffAPIError("expired", kind="unauthorized")
			return {"id": record_id}

		settings = {"da_registry_domain": "da-registry.test", "da_registry_form_register_id": "reg"}
		with (
			patch.object(frappe, "get_cached_doc", return_value=frappe._dict(settings)),
			patch.object(utils, "sync_account_login", side_effect=login),
			patch.object(utils, "post_staff_api", side_effect=post),
			patch.object(rebuild, "FETCH_WORKERS", 1),
		):
			records, failures = rebuild.RegistryReader().read_many({"u1": "r1", "u2": "r2"})
			# A second reader (another chunk job) takes the shared tokens: no login.
			rebuild.RegistryReader().sign_in()

		self.assertEqual((records, failures), ({"u1": {"id": "r1"}, "u2": {"id": "r2"}}, {}))
		self.assertEqual(len(logins), 2)  # the first sign-in, and one after the refusal
		self.assertEqual(seen[-1], ("r1", "tok2"))  # only the refused read is tried again
		self.assertEqual(len(seen), 3)
		self.assertEqual(frappe.cache.get_value(rebuild.TOKEN_CACHE_KEY, expires=True)[0], "tok2")
