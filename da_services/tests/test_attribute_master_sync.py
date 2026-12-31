"""Master Data attributes -> DA Master code lists (services/attribute_master_sync.py)."""

import frappe
from frappe.tests import IntegrationTestCase

from da_services.integrations.master import MasterDataError
from da_services.services import attribute_master_sync as sync
from da_services.services.attribute_master_sync import AttributeSource, AttributeSyncError, _all_values

PREFIX = "ZZTEST_"  # codes this module owns; only these rows are created and removed


def _positions():
	return [
		{"code": f"{PREFIX}DA", "name": "Test agent", "value_id": f"{PREFIX}DA", "sort_order": 901},
		{
			"code": f"{PREFIX}SENIOR",
			"name": "Test senior agent",
			"value_id": f"{PREFIX}SENIOR",
			"sort_order": 902,
		},
		{"code": f"{PREFIX}SUP", "name": "Test supervisor", "value_id": f"{PREFIX}SUP", "sort_order": 903},
	]


def _site_positions():
	"""The site's own active positions, exactly as stored, so a sync leaves them unchanged."""
	return [
		{"code": r.name, "name": r.position_name, "value_id": r.value_id, "sort_order": r.sort_order}
		for r in frappe.get_all(
			"DA Position",
			filters={"is_active": 1, "name": ("not like", f"{PREFIX}%")},
			fields=["name", "position_name", "value_id", "sort_order"],
		)
	]


def _clear_test_rows():
	frappe.db.delete("DA Position", {"name": ("like", f"{PREFIX}%")})


class FakeSource:
	"""Master Data answering with the test values next to the site's real positions."""

	def __init__(self, values):
		self.values = values

	def attribute_values(self, attribute_id):
		if attribute_id != "DA_POSITION" or not self.values:
			return []
		return [*_site_positions(), *self.values]


class FakeClient:
	"""get_attribute_values answering with the raw Master Data rows, one page."""

	def __init__(self, rows, error=None):
		self.rows, self.error, self.calls = rows, error, 0

	def get_attribute_values(self, attribute_id, current_page=1, page_size=100):
		self.calls += 1
		if self.error:
			raise self.error
		return (self.rows if current_page == 1 else []), {"number_of_pages": 1}


def _row(name):
	return frappe.db.get_value("DA Position", name, "*", as_dict=True)


class TestAttributeMasterSync(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_clear_test_rows()
		# The sync commits; commit the clear too so that its rollback cannot bring rows back.
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def tearDown(self):
		_clear_test_rows()
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def test_first_run_inserts(self):
		counts = sync.sync_attribute_masters(FakeSource(_positions()))
		self.assertEqual(counts["DA Position"]["inserted"], 3)
		self.assertEqual(counts["DA Position"]["deactivated"], 0)  # the site's own rows stay
		row = _row(f"{PREFIX}SENIOR")
		self.assertEqual((row.position_name, row.sort_order, row.is_active), ("Test senior agent", 902, 1))
		self.assertEqual((row.value_id, row.is_development_agent), (f"{PREFIX}SENIOR", 0))
		self.assertIsNotNone(row.last_synced_at)

	def test_sync_keeps_is_development_agent(self):
		sync.sync_attribute_masters(FakeSource(_positions()))
		frappe.db.set_value("DA Position", f"{PREFIX}DA", "is_development_agent", 1)
		values = _positions()
		values[0]["name"] = "Test agent renamed"
		sync.sync_attribute_masters(FakeSource(values))
		row = _row(f"{PREFIX}DA")
		self.assertEqual((row.position_name, row.is_development_agent), ("Test agent renamed", 1))

	def test_update_deactivate_and_reactivate(self):
		sync.sync_attribute_masters(FakeSource(_positions()))

		values = _positions()
		values[0]["name"] = "Test agent (DA)"
		del values[2]  # the supervisor dropped
		counts = sync.sync_attribute_masters(FakeSource(values))["DA Position"]
		self.assertEqual((counts["updated"], counts["deactivated"]), (1, 1))
		self.assertEqual(_row(f"{PREFIX}DA").position_name, "Test agent (DA)")
		self.assertEqual(_row(f"{PREFIX}SUP").is_active, 0)

		counts = sync.sync_attribute_masters(FakeSource(_positions()))["DA Position"]
		self.assertEqual(counts["updated"], 2)  # renamed back + the supervisor reactivated
		self.assertEqual(_row(f"{PREFIX}SUP").is_active, 1)

	def test_empty_answer_changes_nothing(self):
		sync.sync_attribute_masters(FakeSource(_positions()))
		with self.assertRaises(AttributeSyncError):
			sync.sync_attribute_masters(FakeSource([]))
		self.assertEqual(frappe.db.count("DA Position", {"name": ("like", f"{PREFIX}%"), "is_active": 1}), 3)

	def test_raw_rows_mapped_and_deduplicated(self):
		raw = [
			{
				"attribute_id": "DA_POSITION",
				"value_id": "ADMIN",
				"value_code": "admin",
				"value_display": "Admin",
				"parent_value_id": None,
				"sort_order": 6,
			},
			{
				"attribute_id": "DA_POSITION",
				"value_id": "ADMIN",
				"value_code": "ADMIN",
				"value_display": "Admin",
				"parent_value_id": None,
				"sort_order": 6,
			},
			{
				"attribute_id": "GENDER",
				"value_id": "MALE",
				"value_code": "MALE",
				"value_display": "Male",
				"sort_order": 1,
			},
		]
		values = _all_values(FakeClient(raw), "DA_POSITION")
		self.assertEqual(values, [{"code": "ADMIN", "name": "Admin", "value_id": "ADMIN", "sort_order": 6}])

	def test_unauthorized_logs_in_again_once(self):
		source = AttributeSource()
		clients = [
			FakeClient([], error=MasterDataError("expired", kind="unauthorized")),
			FakeClient(
				[
					{
						"attribute_id": "DA_POSITION",
						"value_id": "ADMIN",
						"value_code": "ADMIN",
						"value_display": "Admin",
						"sort_order": 6,
					}
				]
			),
		]
		logins = []

		def _login():
			logins.append(1)
			source._client = clients[len(logins) - 1]

		source._login = _login
		self.assertEqual([v["code"] for v in source.attribute_values("DA_POSITION")], ["ADMIN"])
		self.assertEqual(len(logins), 2)  # the first login, then one more after the 401
