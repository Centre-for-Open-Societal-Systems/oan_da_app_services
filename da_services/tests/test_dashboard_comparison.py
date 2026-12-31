"""Geography breakdown API — codes-only woreda/kebele rows (dashboard.geography_breakdown).

Visibility is DocPerm + User Permissions via ``frappe.get_list``. FE supplies ``level``.
Farmers + agents (+ kebeles on woreda view).
"""

import frappe
from frappe.tests import IntegrationTestCase

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ensure_root
from da_services.services import constants as C
from da_services.services import dashboard
from da_services.tests.fixtures import as_user, ensure_geo_masters, set_username

ADMIN = "cmp-admin@da.local"
SUP = "cmp-sup@da.local"
DA1 = "cmp-da1@da.local"
AGENT_A = "cmp-agent-a@da.local"
AGENT_B = "cmp-agent-b@da.local"
DA_POS = "ZZTEST-CMP-DA"
USERS = (ADMIN, SUP, DA1, AGENT_A, AGENT_B)
CMP_USERNAMES = ("CMP-DA-A", "CMP-DA-B")
# Shared kebele farmer_count / grievance_count values restored after suite (setUp commits pins).
_SAVED_KEBELE_FARMER_COUNTS: dict[str, int] | None = None
_SAVED_KEBELE_GRIEVANCE_COUNTS: dict[str, int] | None = None


def _user(email, roles):
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	u = frappe.get_doc("User", email)
	for r in roles:
		if r not in frappe.get_roles(email):
			u.add_roles(r)
	return email


def _clear_cmp_usernames():
	"""Drop CMP-DA-* usernames from any User so they cannot leak into my-team queries."""
	for username in CMP_USERNAMES:
		for name in frappe.get_all("User", filters={"username": username}, pluck="name"):
			frappe.db.set_value("User", name, "username", None, update_modified=False)
	for user in USERS:
		if frappe.db.exists("User", user):
			frappe.db.set_value("User", user, "username", None, update_modified=False)


def _delete_hierarchy_rows(*, user_in=None, designation=None):
	filters = {}
	if user_in is not None:
		filters["user"] = ("in", user_in)
	if designation is not None:
		filters["designation"] = designation
	if not filters:
		return
	for name in frappe.get_all("DA Hierarchy", filters=filters, pluck="name", order_by="lft desc"):
		frappe.delete_doc("DA Hierarchy", name, ignore_permissions=True, force=True)


def _restore_kebele_farmer_counts():
	global _SAVED_KEBELE_FARMER_COUNTS
	if _SAVED_KEBELE_FARMER_COUNTS is None:
		return
	for name, count in _SAVED_KEBELE_FARMER_COUNTS.items():
		if frappe.db.exists("DA Kebele", name):
			frappe.db.set_value("DA Kebele", name, "farmer_count", count, update_modified=False)
	_SAVED_KEBELE_FARMER_COUNTS = None


def _restore_kebele_grievance_counts():
	global _SAVED_KEBELE_GRIEVANCE_COUNTS
	if _SAVED_KEBELE_GRIEVANCE_COUNTS is None:
		return
	for name, count in _SAVED_KEBELE_GRIEVANCE_COUNTS.items():
		if frappe.db.exists("DA Kebele", name):
			frappe.db.set_value("DA Kebele", name, "grievance_count", count, update_modified=False)
	_SAVED_KEBELE_GRIEVANCE_COUNTS = None


def _cleanup():
	"""Remove only this suite's rows. Commit so cleanup survives setUp's commit."""
	_clear_cmp_usernames()
	frappe.db.delete("User Permission", {"user": ("in", USERS)})
	_delete_hierarchy_rows(user_in=USERS)
	_delete_hierarchy_rows(designation=DA_POS)
	for user in USERS:
		if frappe.db.exists("User", user):
			frappe.delete_doc("User", user, ignore_permissions=True, force=True)
	frappe.db.delete("DA Position", {"name": DA_POS})
	_restore_kebele_farmer_counts()
	_restore_kebele_grievance_counts()
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


class TestDashboardComparison(IntegrationTestCase):
	def setUp(self):
		global _SAVED_KEBELE_FARMER_COUNTS, _SAVED_KEBELE_GRIEVANCE_COUNTS
		frappe.set_user("Administrator")
		ensure_geo_masters()
		ensure_root()
		_cleanup()
		self.addCleanup(_cleanup)

		_user(ADMIN, [C.ROLE_ADMIN])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(DA1, [C.ROLE_DA])
		_user(AGENT_A, [C.ROLE_DA])
		_user(AGENT_B, [C.ROLE_DA])
		set_username(AGENT_A, "CMP-DA-A")
		set_username(AGENT_B, "CMP-DA-B")

		frappe.get_doc(
			{
				"doctype": "DA Position",
				"position_code": DA_POS,
				"position_name": DA_POS,
				"is_development_agent": 1,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)

		# Supervisor scope = User Permission on DA Woreda (get_list).
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": SUP,
				"allow": "DA Woreda",
				"for_value": "ET04-W01",
			}
		).insert(ignore_permissions=True)

		# Two DAs under ET04-W01-K03; one under ET04-W01-K07.
		frappe.get_doc(
			{
				"doctype": "DA Hierarchy",
				"user": AGENT_A,
				"designation": DA_POS,
				"region": "ET04",
				"zone": "ET04-Z01",
				"woreda": "ET04-W01",
				"kebele": "ET04-W01-K03",
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "DA Hierarchy",
				"user": AGENT_B,
				"designation": DA_POS,
				"region": "ET04",
				"zone": "ET04-Z01",
				"woreda": "ET04-W01",
				"kebele": "ET04-W01-K07",
			}
		).insert(ignore_permissions=True)

		# Pin farmer counts on two kebeles (and zero others in this woreda for stable asserts).
		_SAVED_KEBELE_FARMER_COUNTS = {
			row.name: int(row.farmer_count or 0)
			for row in frappe.get_all(
				"DA Kebele",
				filters={"woreda": "ET04-W01", "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
				fields=["name", "farmer_count"],
			)
		}
		frappe.db.set_value(
			"DA Kebele",
			{"woreda": "ET04-W01", "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
			"farmer_count",
			0,
			update_modified=False,
		)
		frappe.db.set_value("DA Kebele", "ET04-W01-K03", "farmer_count", 120, update_modified=False)
		frappe.db.set_value("DA Kebele", "ET04-W01-K07", "farmer_count", 80, update_modified=False)

		# Pin grievance counts on two kebeles (zero others in the woreda for stable asserts).
		_SAVED_KEBELE_GRIEVANCE_COUNTS = {
			row.name: int(row.grievance_count or 0)
			for row in frappe.get_all(
				"DA Kebele",
				filters={"woreda": "ET04-W01", "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
				fields=["name", "grievance_count"],
			)
		}
		frappe.db.set_value(
			"DA Kebele",
			{"woreda": "ET04-W01", "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
			"grievance_count",
			0,
			update_modified=False,
		)
		frappe.db.set_value("DA Kebele", "ET04-W01-K03", "grievance_count", 5, update_modified=False)
		frappe.db.set_value("DA Kebele", "ET04-W01-K07", "grievance_count", 3, update_modified=False)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def test_level_required(self):
		with self.assertRaises(frappe.ValidationError):
			with as_user(ADMIN):
				dashboard.geography_breakdown(limit=50, start=0)

	def test_woreda_breakdown_codes_only(self):
		with as_user(ADMIN):
			out = dashboard.geography_breakdown(
				level="woreda", zone="ET04-Z01", sort_by="name", sort_order="asc", limit=50, start=0
			)
		self.assertEqual(out["view"], "woreda")
		self.assertNotIn("range", out)
		row = next(r for r in out["rows"] if r["woreda"] == "ET04-W01")
		self.assertEqual(row["farmers"], 200)
		self.assertEqual(
			row["kebeles"],
			frappe.db.count(
				"DA Kebele",
				{"woreda": "ET04-W01", "is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
			),
		)
		self.assertEqual(row["agents"], 2)
		self.assertEqual(row["zone"], "ET04-Z01")
		self.assertEqual(row["grievances"], 8)
		self.assertNotIn("woreda_name", row)
		self.assertNotIn("zone_name", row)
		self.assertNotIn("status", row)
		self.assertNotIn("visit_pct", row)

	def test_kebele_breakdown_codes_only_scoped(self):
		with as_user(SUP):
			out = dashboard.geography_breakdown(
				level="kebele", sort_by="name", sort_order="asc", limit=50, start=0
			)
		self.assertEqual(out["view"], "kebele")
		by_code = {r["kebele"]: r for r in out["rows"]}
		self.assertIn("ET04-W01-K03", by_code)
		self.assertIn("ET04-W01-K07", by_code)
		# Outside User Permission woreda must not appear.
		self.assertNotIn("ET03-W02-K01", by_code)

		k03 = by_code["ET04-W01-K03"]
		self.assertEqual(k03["farmers"], 120)
		self.assertEqual(k03["agents"], 1)
		self.assertEqual(k03["woreda"], "ET04-W01")
		self.assertEqual(k03["grievances"], 5)
		self.assertNotIn("kebele_name", k03)
		self.assertNotIn("woreda_name", k03)
		self.assertNotIn("visit_pct", k03)
		self.assertNotIn("status", k03)

		k07 = by_code["ET04-W01-K07"]
		self.assertEqual(k07["farmers"], 80)
		self.assertEqual(k07["agents"], 1)
		self.assertEqual(k07["grievances"], 3)
		# Sorted by name asc → K03 before K07
		codes = [r["kebele"] for r in out["rows"]]
		self.assertLess(codes.index("ET04-W01-K03"), codes.index("ET04-W01-K07"))

	def test_sort_by_grievances_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			with as_user(ADMIN):
				dashboard.geography_breakdown(level="woreda", sort_by="grievances", limit=50, start=0)

	def test_da_get_list_scope_no_role_403(self):
		"""No role-based 403; DA visibility is whatever get_list returns."""
		with as_user(DA1):
			out = dashboard.geography_breakdown(level="woreda", zone="ET04-Z01", limit=50, start=0)
		self.assertEqual(out["view"], "woreda")
		self.assertIsInstance(out["rows"], list)

	def test_search_and_total_match_page_filters(self):
		"""Search uses DB like filters; total is COUNT of the same filter set."""
		with as_user(ADMIN):
			out = dashboard.geography_breakdown(
				level="woreda",
				zone="ET04-Z01",
				search="ET04-W01",
				limit=10,
				start=0,
			)
		self.assertEqual(out["total"], len(out["rows"]))
		self.assertEqual(out["page"]["limit"], 10)
		self.assertTrue(
			all("ET04-W01" in (r["woreda"] or "") or "ET04-W01" in (r["zone"] or "") for r in out["rows"])
		)
