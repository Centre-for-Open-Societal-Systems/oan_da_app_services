"""Agent ↔ Kebele assignment: master areas, geofence, list, coverage, assign (DA-37, DA-38)."""

import json
import unittest

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

from da_services.api.v1 import assignments as api
from da_services.integrations.da_registry.client import DARegistryUnavailable
from da_services.services import assignments as svc
from da_services.services import constants as C
from da_services.tests.da_registry_mock import MockDARegistryClient
from da_services.tests.fixtures import (
	as_user,
	ensure_da_user,
	ensure_geo_masters,
	set_da_registry_id,
	set_username,
)
from da_services.utils import geofence

DA1 = "asg-da1@da.local"  # DA-000001, ET04 / ET04-W01
DA2 = "asg-da2@da.local"  # DA-000002
DA3 = "asg-da3@da.local"  # DA-000003
SUP = "asg-sup@da.local"  # Supervisor ET04-W01
EXEC = "asg-exec@da.local"  # Executive ET04
COMMS = "asg-comms@da.local"

AREAS = [
	("ET04", "Region", None, "Oromia"),
	("ET04-Z01", "Zone", "ET04", "West Shewa"),
	("ET04-W01", "Woreda", "ET04-Z01", "Bako Tibe"),
	("ET04-W01-K01", "Kebele", "ET04-W01", "Bako 01"),
	("ET04-W01-K03", "Kebele", "ET04-W01", "Dambi Gobu"),
	("ET04-W01-K07", "Kebele", "ET04-W01", "Gombo"),
	("ET03", "Region", None, "Amhara"),
	("ET03-Z02", "Zone", "ET03", "North Shewa"),
	("ET03-W02", "Woreda", "ET03-Z02", "Ankober"),
	("ET03-W02-K01", "Kebele", "ET03-W02", "Ankober 01"),
]
BOX = {
	"type": "Polygon",
	"coordinates": [[[37.50, 9.08], [37.62, 9.08], [37.62, 9.17], [37.50, 9.17], [37.50, 9.08]]],
}
AREA = ("region", "zone", "woreda", "kebele")
DOCTYPES = ("DA Notification", "DA Kebele Assignment", "DA Administrative Area", "DA RBAC Assignment")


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


def _grant(user, role, **kw):
	doc = frappe.new_doc("DA RBAC Assignment")
	doc.user = user
	doc.role = role
	doc.effective_from = today()
	for k, v in kw.items():
		setattr(doc, k, v)
	doc.insert(ignore_permissions=True, ignore_links=True)
	return doc


def _ctx(user):
	return user


class TestGeofence(unittest.TestCase):
	def test_point_in_polygon_and_holes(self):
		self.assertTrue(geofence.point_in_boundary(9.12, 37.56, BOX))
		self.assertFalse(geofence.point_in_boundary(9.30, 37.56, BOX))
		donut = {
			"type": "Polygon",
			"coordinates": [
				BOX["coordinates"][0],
				[[37.55, 9.11], [37.57, 9.11], [37.57, 9.13], [37.55, 9.13], [37.55, 9.11]],
			],
		}
		self.assertFalse(geofence.point_in_boundary(9.12, 37.56, donut))  # inside the hole
		self.assertTrue(geofence.point_in_boundary(9.09, 37.51, donut))
		multi = {"type": "MultiPolygon", "coordinates": [BOX["coordinates"]]}
		self.assertTrue(geofence.point_in_boundary(9.12, 37.56, multi))
		self.assertTrue(geofence.point_in_boundary(9.12, 37.56, {"type": "Feature", "geometry": BOX}))
		with self.assertRaises(ValueError):
			geofence.point_in_boundary(9.12, 37.56, {"type": "Point"})

	def test_check_reports_not_checked_when_data_is_missing(self):
		self.assertEqual(geofence.check(None, None, BOX, "K")[0], geofence.NOT_CHECKED)
		self.assertEqual(
			geofence.check(9.12, 37.56, None, "K"), (geofence.NOT_CHECKED, "No boundary data for K")
		)
		self.assertEqual(geofence.check(9.12, 37.56, BOX, "K")[0], geofence.IN_BOUNDARY)
		self.assertEqual(geofence.check(9.30, 37.56, BOX, "K")[0], geofence.OUT_OF_BOUNDS)
		self.assertEqual(geofence.check(9.12, 37.56, {"type": "Point"}, "K")[0], geofence.NOT_CHECKED)


class TestAssignments(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for dt in DOCTYPES:
			frappe.db.delete(dt)
		MockDARegistryClient.reset()  # pushes mutate the fixture postings
		for code, level, parent, name_en in AREAS:
			doc = frappe.new_doc("DA Administrative Area")
			doc.code, doc.level, doc.parent_area, doc.name_en = code, level, parent, name_en
			if code == "ET04-W01-K03":
				doc.boundary_geojson = json.dumps(BOX)
			doc.insert(ignore_permissions=True, ignore_links=True)
		ensure_geo_masters()  # DA Kebele Assignment.kebele links to DA Kebele
		# farmers comes from DA Kebele.farmer_count: start the test Kebeles at 0.
		frappe.db.set_value("DA Kebele", {"name": ("like", "ET0%-W0%-K0%")}, "farmer_count", 0)
		_user(DA1, [C.ROLE_DA])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(EXEC, [C.ROLE_EXECUTIVE])
		_user(COMMS, [C.ROLE_COMMS])
		set_da_registry_id(DA1, "DA-000001")
		set_username(DA1, "DA-000001")  # assign() posts DA-000001 to the User with this username
		for user, da_id in ((DA2, "DA-000002"), (DA3, "DA-000003")):
			_user(user, [C.ROLE_DA])
			set_username(user, da_id)
		_grant(DA1, C.ROLE_DA, da_id="DA-000001", region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(EXEC, C.ROLE_EXECUTIVE, region_scope="ET04")
		_grant(COMMS, C.ROLE_COMMS)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.local.request = None

	def tearDown(self):
		frappe.set_user("Administrator")
		for dt in DOCTYPES:
			frappe.db.delete(dt)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		MockDARegistryClient.reset()

	# -- master ------------------------------------------------------------------------

	def test_area_tree_rules_and_ancestors(self):
		bad = frappe.new_doc("DA Administrative Area")
		bad.code, bad.level, bad.parent_area, bad.name_en = "ET04-W01-K99", "Kebele", "ET04", "wrong parent"
		with self.assertRaises(frappe.ValidationError):
			bad.insert(ignore_permissions=True, ignore_links=True)
		tree = frappe.get_doc("DA Administrative Area", "ET04-W01-K03").ancestors()
		self.assertEqual(
			tree, {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K03"}
		)

	# -- list / me / coverage ------------------------------------------------------------

	def test_coverage_states(self):
		frappe.set_user(SUP)
		out = api.coverage(woreda="ET04-W01")
		self.assertEqual(out["status"], "success", out)
		cov = {k["kebele"]: k for k in out["data"]["kebeles"]}
		self.assertEqual(cov["ET04-W01-K03"]["coverage"], "Full")  # DA-000001 active
		self.assertEqual(cov["ET04-W01-K07"]["coverage"], "Agent on leave")  # DA-000002
		self.assertEqual(cov["ET04-W01-K01"]["coverage"], "Uncovered")
		self.assertEqual(cov["ET04-W01-K03"]["farmers"], 128)
		self.assertIsNone(cov["ET04-W01-K03"]["households"])
		self.assertEqual(
			out["data"]["summary"],
			{"kebeles": 3, "full": 1, "uncovered": 1, "flagged": 0, "agent_on_leave": 1},
		)

	# -- assign (service, used by seed_demo) ------------------------------------------------

	def test_coordinates_are_validated(self):
		frappe.set_user("Administrator")
		for bad in (
			{"lat": 91, "lng": 37.5},
			{"lat": 9.1, "lng": -181},
			{"lat": "x", "lng": 37.5},
			{"lat": 9.1},
		):
			with self.assertRaises(frappe.ValidationError, msg=bad):
				with as_user("Administrator"):
					svc.assign(da_id="DA-000001", kebele="ET04-W01-K03", da_location=bad)
		self.assertEqual(frappe.db.count("DA Kebele Assignment"), 0)
		with self.assertRaises(ValueError):
			geofence.validate_coordinates(float("nan"), 0)

	def test_assign_maps_the_da_id_to_its_user(self):
		frappe.set_user("Administrator")
		with as_user("Administrator"):
			out = svc.assign(da_id="DA-000001", kebele="ET04-W01-K03")
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", out["name"], "user"), DA1)

	def test_assign_needs_a_user_with_the_da_id(self):
		frappe.set_user("Administrator")
		set_username(DA1, None)
		with self.assertRaisesRegex(frappe.ValidationError, r"No user has username \(DA-ID\) DA-000001"):
			with as_user("Administrator"):
				svc.assign(da_id="DA-000001", kebele="ET04-W01-K03")
		self.assertEqual(frappe.db.count("DA Kebele Assignment"), 0)

	def test_client_op_id_is_unique_in_the_database(self):
		frappe.set_user("Administrator")
		with as_user("Administrator"):
			a = svc.assign(da_id="DA-000001", kebele="ET04-W01-K03", client_op_id="kas-db-1")
		doc = frappe.get_doc(
			{
				"doctype": "DA Kebele Assignment",
				"user": ensure_da_user("DA-000001"),
				"da_id": "DA-000001",
				"kebele": "ET04-W01-K01",
				"state": "Effective",
				"mode": "Automatic",
				"effective_date": today(),
				"client_op_id": "kas-db-1",
			}
		)
		with self.assertRaises(frappe.DuplicateEntryError):
			doc.insert(ignore_permissions=True, ignore_links=True)
		self.assertEqual(
			frappe.db.get_value("DA Kebele Assignment", {"client_op_id": "kas-db-1"}, "name"), a["name"]
		)
		self.assertEqual(frappe.db.count("DA Kebele Assignment", {"client_op_id": ("is", "set")}), 1)

	def test_assignment_rows_cannot_be_deleted(self):
		frappe.set_user("Administrator")
		with as_user("Administrator"):
			a = svc.assign(da_id="DA-000001", kebele="ET04-W01-K03")
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("DA Kebele Assignment", a["name"], ignore_permissions=True)

	# -- GET /assignments --------------------------------------------------------------------

	def _post(self, user, kebele, **kw):
		"""POST /assignments as the current session user; returns the response."""
		return api.assign(user=user, kebele=kebele, **kw)

	def _seed_three(self):
		"""DA1 in ET04-W01, DA2 in ET03-W02, DA3 in ET04-W09 (Zone ET04-Z02)."""
		frappe.set_user("Administrator")
		for user, kebele in ((DA1, "ET04-W01-K03"), (DA2, "ET03-W02-K01"), (DA3, "ET04-W09-K01")):
			out = self._post(user, kebele)
			self.assertEqual(out["status"], "success", out)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def test_list_returns_the_row_shape(self):
		self._seed_three()
		out = api.list_assignments(kebele="ET04-W01-K03")
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["meta"]["total"], 1)
		row = out["data"][0]
		name = frappe.db.get_value("DA Kebele Assignment", {"user": DA1}, "name")
		self.assertEqual(
			row,
			{
				"da_id": "DA-000001",
				"agent": frappe.db.get_value("User", DA1, "full_name"),
				"region": "ET04",
				"woreda": "ET04-W01",
				"kebele": "ET04-W01-K03",
				"farmers": 0,
				"status": "Active",
				"assignment_status": "Proposed",  # as POST creates it
				"assignment_id": name,
				"effective_date": frappe.db.get_value("DA Kebele Assignment", name, "effective_date"),
				"geofence": "Not checked",
				"geofence_reason": None,
				"mode": "Automatic",
				"assigned_by": frappe.db.get_value("User", "Administrator", "full_name"),
				"flagged": None,
			},
		)

	def test_farmers_is_the_da_kebele_count_of_the_kebele_else_woreda_else_region(self):
		from da_services.services import geo
		from da_services.services.hierarchy_farmer_count import farmers_by_location

		for kebele, farmers in (("ET04-W01-K03", 11), ("ET04-W01-K01", 4), ("ET04-W09-K01", 6)):
			frappe.db.set_value("DA Kebele", kebele, "farmer_count", farmers, update_modified=False)
		self._seed_three()

		rows = {r["kebele"]: r["farmers"] for r in api.list_assignments()["data"]}
		self.assertEqual((rows["ET04-W01-K03"], rows["ET04-W09-K01"], rows["ET03-W02-K01"]), (11, 6, 0))
		self.assertEqual(self._post(DA1, "ET04-W01-K01")["data"]["farmers"], 4)  # POST too

		in_region = sum(
			k.farmer_count
			for k in frappe.get_all(
				"DA Kebele",
				filters={"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
				fields=["name", "farmer_count"],
			)
			if geo.ancestors_of_kebele(k.name)["region"] == "ET04"
		)
		self.assertEqual(
			farmers_by_location(
				[
					{"woreda": "ET04-W01"},  # no Kebele: the Woreda's sum
					{"kebele": C.NOT_ASSIGNED_KEBELE, "woreda": "ET04-W01"},  # not a place
					{"region": "ET04"},  # the Region's sum
					{},
				]
			),
			[15, 15, in_region, 0],
		)
		self.assertGreaterEqual(in_region, 21)

	def test_list_multi_select_filters(self):
		self._seed_three()
		frappe.set_user("Administrator")

		def da_ids(**kw):
			out = api.list_assignments(**kw)
			self.assertEqual(out["status"], "success", out)
			self.assertEqual(out["meta"]["total"], len(out["data"]))
			return {r["da_id"] for r in out["data"]}

		self.assertEqual(da_ids(), {"DA-000001", "DA-000002", "DA-000003"})  # no filter
		self.assertEqual(da_ids(woreda="ET04-W01"), {"DA-000001"})
		self.assertEqual(da_ids(woreda="ET04-W01, ET03-W02"), {"DA-000001", "DA-000002"})  # comma list
		self.assertEqual(da_ids(woreda='["ET04-W01","ET03-W02"]'), {"DA-000001", "DA-000002"})  # JSON
		self.assertEqual(da_ids(woreda=["ET04-W01", "ET03-W02"]), {"DA-000001", "DA-000002"})  # list
		self.assertEqual(da_ids(region="ET04"), {"DA-000001", "DA-000003"})
		self.assertEqual(da_ids(zone="ET04-Z02"), {"DA-000003"})
		self.assertEqual(da_ids(kebele="ET04-W01-K03,ET03-W02-K01"), {"DA-000001", "DA-000002"})
		self.assertEqual(da_ids(region="ET04", woreda="ET03-W02"), set())  # filters combine with AND
		self.assertEqual(api.list_assignments(woreda='["bad"')["code"], "VALIDATION_ERROR")

	def test_list_pages_and_counts_all_rows(self):
		self._seed_three()
		frappe.set_user("Administrator")
		first = api.list_assignments(limit=2)
		second = api.list_assignments(limit=2, start=2)
		self.assertEqual((len(first["data"]), first["meta"]["total"]), (2, 3))
		self.assertEqual((len(second["data"]), second["meta"]["total"]), (1, 3))
		self.assertFalse(
			{r["assignment_id"] for r in first["data"]} & {r["assignment_id"] for r in second["data"]}
		)

	def test_list_needs_read_permission(self):
		self._seed_three()
		frappe.set_user(COMMS)
		out = api.list_assignments()
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 403)

	# -- POST /assignments -------------------------------------------------------------------

	def test_post_creates_a_proposed_row(self):
		frappe.set_user(SUP)
		out = self._post(
			DA1,
			"ET04-W01-K03",
			region="ET04",
			zone="ET04-Z01",
			woreda="ET04-W01",
			effective_date=add_days(today(), 7),
			reason="Coverage gap",
			client_op_id="kas-1",
		)
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["message"], "Assignment proposed")
		row = out["data"]
		doc = frappe.get_doc("DA Kebele Assignment", row["assignment_id"])
		self.assertEqual(
			(doc.user, doc.da_id, doc.kebele, doc.state, doc.mode),
			(DA1, "DA-000001", "ET04-W01-K03", "Proposed", "Automatic"),
		)
		self.assertEqual((doc.region, doc.zone, doc.woreda), ("ET04", "ET04-Z01", "ET04-W01"))
		self.assertEqual(
			(str(doc.effective_date), doc.reason, doc.client_op_id),
			(add_days(today(), 7), "Coverage gap", "kas-1"),
		)
		self.assertEqual(doc.owner, SUP)
		self.assertEqual(
			(row["da_id"], row["assignment_status"], row["mode"], row["status"], row["farmers"]),
			("DA-000001", "Proposed", "Automatic", "Active", 0),
		)
		self.assertEqual(row["agent"], frappe.db.get_value("User", DA1, "full_name"))
		self.assertEqual(row["assigned_by"], frappe.db.get_value("User", SUP, "full_name"))

	def test_post_defaults_and_area_from_kebele(self):
		frappe.set_user("Administrator")
		# region / zone / woreda must exist, but the saved row takes them from the Kebele
		row = self._post(DA1, "ET04-W01-K03", region="ET03", zone="ET03-Z02", woreda="ET03-W02")["data"]
		doc = frappe.get_doc("DA Kebele Assignment", row["assignment_id"])
		self.assertEqual((doc.region, doc.zone, doc.woreda), ("ET04", "ET04-Z01", "ET04-W01"))
		self.assertEqual(str(doc.effective_date), today())

	def test_post_validation(self):
		frappe.set_user("Administrator")
		frappe.db.commit()  # nosemgrep: error calls below roll back uncommitted rows
		for kw in ({"user": DA1}, {"kebele": "ET04-W01-K03"}, {}):
			out = api.assign(**kw)
			self.assertEqual((out["status"], out["code"]), ("error", "VALIDATION_ERROR"), kw)
		for bad in ({"region": "NOPE"}, {"kebele": "NOPE"}, {"user": "nobody@da.local"}):
			kw = {"user": DA1, "kebele": "ET04-W01-K03", **bad}
			self.assertEqual(api.assign(**kw)["status"], "error", bad)
		self.assertEqual(frappe.db.count("DA Kebele Assignment"), 0)

	def test_post_supersedes_the_previous_row(self):
		frappe.set_user("Administrator")
		first = self._post(DA1, "ET04-W01-K03")["data"]["assignment_id"]
		second = self._post(DA1, "ET04-W01-K01", reason="Moved")["data"]["assignment_id"]
		self.assertEqual(
			frappe.db.get_value("DA Kebele Assignment", first, ["state", "superseded_by"]),
			("Superseded", second),
		)
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", second, "supersedes"), first)
		rows = api.list_assignments(kebele="ET04-W01-K03,ET04-W01-K01")["data"]
		self.assertEqual(
			{r["assignment_id"]: r["assignment_status"] for r in rows},
			{first: "Superseded", second: "Proposed"},
		)

	def test_post_client_op_id_is_unique(self):
		frappe.set_user("Administrator")
		self.assertEqual(self._post(DA1, "ET04-W01-K03", client_op_id="kas-dup")["status"], "success")
		frappe.db.commit()  # nosemgrep: the error call below rolls back uncommitted rows
		self.assertEqual(self._post(DA1, "ET04-W01-K01", client_op_id="kas-dup")["status"], "error")
		self.assertEqual(frappe.db.count("DA Kebele Assignment", {"client_op_id": "kas-dup"}), 1)

	def test_post_needs_create_permission(self):
		frappe.db.commit()  # nosemgrep: error calls below roll back uncommitted rows
		for user in (DA1, EXEC, COMMS):
			frappe.set_user(user)
			out = self._post(DA1, "ET04-W01-K03")
			self.assertEqual(out["status"], "error", user)
			self.assertEqual(frappe.response.get("http_status_code"), 403, user)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.count("DA Kebele Assignment"), 0)

	def test_post_is_proposed_and_leaves_the_effective_row_and_notifies_nobody(self):
		frappe.set_user("Administrator")
		effective = self._effective(DA1, "ET04-W01-K03")
		frappe.set_user(SUP)
		out = self._post(DA1, "ET04-W01-K01", reason="Coverage gap")
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["assignment_status"], "Proposed")
		# Not in force yet: the Effective row stays, and the DA hears nothing about the proposal
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", effective, "state"), "Effective")
		self.assertEqual(
			frappe.db.count("DA Notification", {"user": DA1, "reference_name": out["data"]["assignment_id"]}),
			0,
		)

	def test_a_new_effective_row_notifies_the_da(self):
		from unittest.mock import patch

		frappe.set_user("Administrator")
		name = self._effective(DA1, "ET04-W01-K03", reason="Coverage gap")
		notes = frappe.get_all(
			"DA Notification",
			filters={"user": DA1, "event": "assignment_created"},
			fields=["kind", "title", "body", "href", "reference_doctype", "reference_name", "da_id"],
		)
		self.assertEqual(len(notes), 1)
		self.assertEqual(
			dict(notes[0]),
			{
				"kind": "Assignment",
				"title": "Assigned to " + frappe.db.get_value("DA Kebele", "ET04-W01-K03", "kebele_name"),
				"body": "Coverage gap",
				"href": "/assignments",
				"reference_doctype": "DA Kebele Assignment",
				"reference_name": name,
				"da_id": "DA-000001",
			},
		)
		# a notification failure is logged, never fails the assignment
		with patch("da_services.services.notifications.notify", side_effect=RuntimeError("down")):
			self._effective(DA1, "ET04-W01-K01")
		self.assertEqual(frappe.db.count("DA Notification", {"user": DA1}), 1)

	def test_an_effective_row_moves_the_users_hierarchy_node_to_its_area(self):
		from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ensure_root

		frappe.set_user("Administrator")
		ensure_root()
		existed = frappe.db.get_value("DA Hierarchy", {"user": DA1}, ["name", *AREA], as_dict=True)
		if existed:
			self.addCleanup(frappe.db.set_value, "DA Hierarchy", existed.name, {f: existed[f] for f in AREA})
		else:
			frappe.get_doc({"doctype": "DA Hierarchy", "user": DA1}).insert(ignore_permissions=True)
			self.addCleanup(frappe.delete_doc, "DA Hierarchy", DA1, ignore_permissions=True, force=True)
		node = frappe.db.get_value("DA Hierarchy", {"user": DA1}, "name")
		frappe.db.set_value("DA Hierarchy", node, dict.fromkeys(AREA))

		# A Proposed row is not in force: the node stays where it was
		frappe.set_user(SUP)
		self.assertEqual(self._post(DA1, "ET04-W01-K03")["status"], "success")
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("DA Hierarchy", node, AREA), (None, None, None, None))

		# An Effective row moves it, on insert and when a row becomes Effective later
		self._effective(DA1, "ET04-W01-K03")
		self.assertEqual(
			frappe.db.get_value("DA Hierarchy", node, AREA), ("ET04", "ET04-Z01", "ET04-W01", "ET04-W01-K03")
		)
		later = frappe.get_doc(
			{
				"doctype": "DA Kebele Assignment",
				"user": DA1,
				"kebele": "ET04-W01-K01",
				"state": "Proposed",
				"effective_date": today(),
			}
		).insert(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("DA Hierarchy", node, "kebele"), "ET04-W01-K03")
		later.state = "Effective"
		later.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("DA Hierarchy", node, "kebele"), "ET04-W01-K01")

	def test_a_row_saved_as_effective_supersedes_and_notifies_like_a_new_one(self):
		frappe.set_user("Administrator")
		current = self._effective(DA1, "ET04-W01-K03")
		proposed = self._effective(DA1, "ET04-W01-K01", state="Proposed", reason="Moved")
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", current, "state"), "Effective")
		self.assertEqual(frappe.db.count("DA Notification", {"reference_name": proposed}), 0)

		doc = frappe.get_doc("DA Kebele Assignment", proposed)
		doc.state = "Effective"
		doc.save(ignore_permissions=True)
		self.assertEqual(
			frappe.db.get_value("DA Kebele Assignment", current, ["state", "superseded_by"]),
			("Superseded", proposed),
		)
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", proposed, "supersedes"), current)
		self.assertEqual(
			frappe.db.count("DA Notification", {"reference_name": proposed, "event": "assignment_created"}), 1
		)

		# A save without a change of state: no second notification, the newer pending row stays
		newer = self._effective(DA1, "ET04-W09-K01", state="Proposed")
		doc.reload()
		doc.reason = "Edited"
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", newer, "state"), "Proposed")
		self.assertEqual(frappe.db.count("DA Notification", {"reference_name": proposed}), 1)

	# -- DA Registry Kebele update ------------------------------------------------------------

	def test_an_effective_row_sends_its_kebele_to_the_registry(self):
		frappe.set_user("Administrator")
		registry = MockDARegistryClient.shared()
		name = self._effective(DA1, "ET04-W01-K03")
		self.assertEqual(len(registry.pushed), 1)
		update = registry.pushed[0]
		self.assertEqual(
			(update.da_id, update.reference, update.approver), ("DA-000001", name, "Administrator")
		)
		self.assertEqual(update.changes["kebele"], "ET04-W01-K03")
		chain = update.changes["geo_code_hierarchy_json"]
		self.assertEqual(chain["lowest_level_value_id"], "ET04-W01-K03")
		self.assertEqual(
			[h["level_value_id"] for h in chain["hierarchy"]][1:],
			["ET04", "ET04-Z01", "ET04-W01", "ET04-W01-K03"],
		)
		row = frappe.db.get_value(
			"DA Kebele Assignment", name, ["registry_sync_state", "registry_reference", "registry_error"]
		)
		self.assertEqual(row, ("Accepted", f"MOCK-{name}-1", None))

	def test_the_registry_is_sent_a_row_once_when_it_becomes_effective(self):
		frappe.set_user("Administrator")
		registry = MockDARegistryClient.shared()
		name = self._effective(DA1, "ET04-W01-K03", state="Proposed")
		self.assertEqual(registry.pushed, [])
		doc = frappe.get_doc("DA Kebele Assignment", name)
		doc.state = "Effective"
		doc.save(ignore_permissions=True)
		self.assertEqual([u.reference for u in registry.pushed], [name])
		doc.reload()
		doc.reason = "Edited"
		doc.save(ignore_permissions=True)  # not a change of state or Kebele: nothing sent
		self.assertEqual(len(registry.pushed), 1)

	def test_a_registry_failure_stops_the_save(self):
		from unittest.mock import patch

		from da_services.integrations.da_registry.schemas import IntegrationResult

		frappe.set_user("Administrator")
		current = self._effective(DA1, "ET04-W01-K03")
		proposed = self._effective(DA1, "ET04-W01-K01", state="Proposed")
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		refused = IntegrationResult(accepted=False, message="Kebele not allowed", error_code="REQ-VAL-001")
		failures = (
			({"return_value": refused}, "Kebele not allowed"),
			({"side_effect": DARegistryUnavailable("timeout")}, "timeout"),
		)
		for mock, reason in failures:
			# A new Effective row: the error names the reason; the request rolls the row back
			with patch.object(MockDARegistryClient, "push_profile_update", **mock):
				with self.assertRaisesRegex(frappe.ValidationError, reason):
					self._effective(DA1, "ET04-W01-K07")
			frappe.db.rollback()
			self.assertFalse(frappe.db.exists("DA Kebele Assignment", {"kebele": "ET04-W01-K07"}))

			# A Proposed row saved as Effective: it stays Proposed, the current row stays in force
			doc = frappe.get_doc("DA Kebele Assignment", proposed)
			doc.state = "Effective"
			with patch.object(MockDARegistryClient, "push_profile_update", **mock):
				with self.assertRaisesRegex(frappe.ValidationError, reason):
					doc.save(ignore_permissions=True)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("DA Kebele Assignment", proposed, "state"), "Proposed")
			self.assertEqual(frappe.db.get_value("DA Kebele Assignment", current, "state"), "Effective")

	def test_rows_from_the_registry_sync_are_not_sent_back(self):
		from da_services.services import da_registry_assignment_sync as sync

		frappe.set_user("Administrator")
		name = sync._ensure_kebele_assignment(DA1, {"kebele_code": "ET04-W01-K03"})
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", name, "state"), "Effective")
		self.assertEqual(MockDARegistryClient.shared().pushed, [])
		self.assertEqual(frappe.db.get_value("DA Kebele Assignment", name, "registry_sync_state"), "Pending")

	def _effective(self, user, kebele, **values):
		"""An Effective row saved directly, as Desk or the DA Registry sync does."""
		return (
			frappe.get_doc(
				{
					"doctype": "DA Kebele Assignment",
					"user": user,
					"kebele": kebele,
					"state": "Effective",
					"mode": "Automatic",
					"effective_date": today(),
					**values,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
