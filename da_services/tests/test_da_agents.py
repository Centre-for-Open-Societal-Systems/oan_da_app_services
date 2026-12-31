"""POST /da-agents (api/v1/agents.py list_da_agents): the Development Agents of the DA Hierarchy,
with filters, search and pages.

Each test makes its own users, DA Positions and DA Hierarchy nodes and removes only those.
"""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

from da_services.api.v1 import agents as api
from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root
from da_services.tests.fixtures import ensure_geo_masters

USERS = ("zztest-daag-1@example.com", "zztest-daag-2@example.com", "zztest-daag-3@example.com")
# A node of the same area and specialisation whose position is not a Development Agent one.
BOSS = "zztest-daag-boss@example.com"
DA_POS, BOSS_POS = "ZZTEST-DAAG-DA", "ZZTEST-DAAG-BOSS"
WOREDA = {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01"}
# Specialisations only these tests use, so other nodes on the site never match.
SPEC_A, SPEC_B = "ZZTEST-DAAG-A", "ZZTEST-DAAG-B"


def _cleanup():
	for user in (*USERS, BOSS):
		if frappe.db.exists("DA Hierarchy", user):
			frappe.delete_doc("DA Hierarchy", user, ignore_permissions=True, force=True)
		if frappe.db.exists("User", user):
			frappe.delete_doc("User", user, ignore_permissions=True, force=True)
	frappe.db.delete("DA Attendance Punch", {"user": ("in", (*USERS, BOSS))})
	frappe.db.delete("DA Position", {"name": ("in", (DA_POS, BOSS_POS))})


def _node(user, first_name, username, **values):
	frappe.get_doc({"doctype": "User", "email": user, "first_name": first_name, "username": username}).insert(
		ignore_permissions=True
	)
	frappe.get_doc({"doctype": "DA Hierarchy", "user": user, **WOREDA, **values}).insert(
		ignore_permissions=True
	)


class TestDAAgents(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		ensure_root()
		_cleanup()
		self.addCleanup(_cleanup)
		for code, is_da in ((DA_POS, 1), (BOSS_POS, 0)):
			frappe.get_doc(
				{
					"doctype": "DA Position",
					"position_code": code,
					"position_name": code,
					"is_development_agent": is_da,
				}
			).insert(ignore_permissions=True)
		for i, (user, spec, kebele) in enumerate(
			zip(USERS, (SPEC_A, SPEC_A, SPEC_B), ("ET04-W01-K01", "ET04-W01-K02", None), strict=True), 1
		):
			_node(
				user,
				f"Zztest Daag {i}",
				f"zzda-00000{i}",
				designation=DA_POS,
				specialisation=spec,
				kebele=kebele,
				fayda_id=f"ZZFAYDA-{i}",
			)
		_node(BOSS, "Zztest Daag Boss", "zzda-boss", designation=BOSS_POS, specialisation=SPEC_A)

	def _call(self, **body):
		# The JSON body: request_fields reads the call's kwargs when there is no request.
		frappe.local.form_dict = frappe._dict()
		frappe.response.pop("http_status_code", None)
		return api.list_da_agents(**body)

	def _list(self, **body):
		out = self._call(**body)
		self.assertEqual(out["status"], "success", out)
		return frappe._dict(agents=out["data"], total=out["meta"]["total"], meta=out["meta"])

	def test_status_filter_hides_inactive_nodes_by_default(self):
		both = [SPEC_A, SPEC_B]
		frappe.db.set_value("DA Hierarchy", USERS[1], "status", "Inactive")
		self.assertEqual([a["user"] for a in self._list(specialisation=both)["agents"]], [USERS[0], USERS[2]])
		self.assertEqual(
			[a["user"] for a in self._list(specialisation=both, status="Inactive")["agents"]], [USERS[1]]
		)
		data = self._list(specialisation=both, status="all")
		self.assertEqual(([a["user"] for a in data["agents"]], data["total"]), (list(USERS), 3))
		self.assertEqual([a["status"] for a in data["agents"]], ["Active", "Inactive", "Active"])
		self.assertEqual(self._call(status="Gone")["code"], "VALIDATION_ERROR")

	def test_multi_value_filters_search_and_pages(self):
		both = [SPEC_A, SPEC_B]
		data = self._list(specialisation=both)
		self.assertEqual([a["user"] for a in data["agents"]], list(USERS))
		self.assertEqual(data["total"], 3)
		self.assertEqual([a["fayda_id"] for a in data["agents"]], ["ZZFAYDA-1", "ZZFAYDA-2", "ZZFAYDA-3"])
		self.assertNotIn(ROOT, [a["name"] for a in data["agents"]])
		# Only Development Agent positions: the boss node never shows, even asked for by user.
		self.assertEqual(self._list(user=[BOSS])["agents"], [])

		self.assertEqual(
			[
				a["user"]
				for a in self._list(specialisation=both, kebele=["ET04-W01-K01", "ET04-W01-K02"])["agents"]
			],
			list(USERS[:2]),
		)
		self.assertEqual([a["user"] for a in self._list(specialisation=[SPEC_B])["agents"]], [USERS[2]])
		self.assertEqual([a["user"] for a in self._list(user=[USERS[1]])["agents"]], [USERS[1]])
		self.assertEqual([a["user"] for a in self._list(da_id="zzda-000003")["agents"]], [USERS[2]])

		# search: part of the DA-ID or of the full name
		self.assertEqual([a["user"] for a in self._list(search="zzda-000002")["agents"]], [USERS[1]])
		self.assertEqual(self._list(specialisation=both, search="zztest daag")["total"], 3)

		page = self._list(specialisation=both, limit=2, start=2)
		self.assertEqual(([a["user"] for a in page["agents"]], page["total"]), ([USERS[2]], 3))
		self.assertEqual(
			page.meta,
			{"api_version": "v1", "count": 1, "limit": 2, "start": 2, "total": 3},
		)

	def test_include_attendance_adds_todays_first_check_in_and_last_check_out(self):
		for action, time, day in (
			("Punch In", "07:00:00", add_days(today(), -1)),  # yesterday's: not today's
			("Punch In", "08:05:00", today()),
			("Punch Out", "17:30:00", today()),
		):
			frappe.get_doc(
				{
					"doctype": "DA Attendance Punch",
					"user": USERS[0],
					"action": action,
					"punched_date": day,
					"punched_time": time,
				}
			).insert(ignore_permissions=True)
		rows = self._list(specialisation=[SPEC_A], include_attendance=True).agents
		self.assertEqual(
			[(a["user"], a["check_in"], a["check_out"]) for a in rows],
			[(USERS[0], "08:05:00", "17:30:00"), (USERS[1], None, None)],
		)
		# Without the flag the rows carry no attendance keys.
		self.assertNotIn("check_in", self._list(specialisation=[SPEC_A]).agents[0])

	def test_a_filter_must_be_a_list_of_strings(self):
		out = self._call(region={"in": ["ET04"]})
		self.assertEqual((out["status"], frappe.response.get("http_status_code")), ("error", 400))
		out = self._call(region=["ET04", 4])
		self.assertEqual((out["status"], frappe.response.get("http_status_code")), ("error", 400))

	def test_an_inactive_development_agent_position_counts_for_nobody(self):
		frappe.db.set_value("DA Position", DA_POS, "is_active", 0)
		self.assertEqual(self._list(specialisation=[SPEC_A, SPEC_B]).agents, [])

	def test_no_development_agent_position_lists_nobody(self):
		# Untick every position for the test, and tick the site's own back afterwards.
		ticked = frappe.get_all("DA Position", filters={"is_development_agent": 1}, pluck="name")
		frappe.db.set_value("DA Position", {"name": ("in", ticked)}, "is_development_agent", 0)
		try:
			data = self._list(specialisation=[SPEC_A, SPEC_B])
			self.assertEqual((data.agents, data.total, data.meta["count"]), ([], 0, 0))
		finally:
			restore = [name for name in ticked if name != DA_POS]
			if restore:
				frappe.db.set_value("DA Position", {"name": ("in", restore)}, "is_development_agent", 1)
