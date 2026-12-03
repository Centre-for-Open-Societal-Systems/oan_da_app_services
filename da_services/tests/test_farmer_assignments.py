"""Farmer Assignment: POST / GET /farmer-assignments (api/v1/farmer_assignments.py)."""

import frappe
from frappe.tests import IntegrationTestCase

from da_services.api.v1 import farmer_assignments as api
from da_services.services import constants as C
from da_services.tests.fixtures import as_user, ensure_geo_masters, ensure_kebele_assignment

DA_ID = "ZZFA-000001"
DA_ID_2 = "ZZFA-000002"  # posted in Amhara
SUP = "zztest-fa-sup@da.local"
FARMER = "zztest-fa-farmer-1"
OROMIA = {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K01"}
AMHARA = {"region": "ET03", "zone": "ET03-Z02", "woreda": "ET03-W02", "kebele": "ET03-W02-K01"}


def _cleanup():
	names = frappe.get_all("Farmer Assignment", {"farmer_id": ("like", "zztest-fa-%")}, pluck="name")
	if names:
		frappe.db.delete(
			"DA Notification", {"reference_doctype": "Farmer Assignment", "reference_name": ("in", names)}
		)
	frappe.db.delete("Farmer Assignment", {"farmer_id": ("like", "zztest-fa-%")})
	frappe.db.delete("DA Kebele Assignment", {"da_id": ("in", [DA_ID, DA_ID_2])})
	frappe.db.delete("User Permission", {"user": SUP})
	if frappe.db.exists("User", SUP):
		frappe.delete_doc("User", SUP, ignore_permissions=True, force=True)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


class TestFarmerAssignments(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		_cleanup()
		self.addCleanup(_cleanup)
		ensure_kebele_assignment(DA_ID, OROMIA["kebele"])
		ensure_kebele_assignment(DA_ID_2, AMHARA["kebele"])
		# A refused call rolls the transaction back (handle_api_errors): keep the fixtures.
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _create(self, **body):
		return api.create_farmer_assignment(**{**OROMIA, "da_id": DA_ID, "farmer_id": FARMER, **body})

	def test_create_then_list(self):
		created = self._create(farmer_name="Aster Mulugeta")
		self.assertEqual(created["status"], "success", created)
		data = created["data"]
		self.assertTrue(data["id"].startswith("FA-"))
		self.assertEqual(
			(data["da_id"], data["kebele"], data["farmer_name"]), (DA_ID, "ET04-W01-K01", "Aster Mulugeta")
		)
		self.assertEqual(data["assigned_by"], "Administrator")

		note = frappe.get_all(
			"DA Notification",
			filters={"reference_doctype": "Farmer Assignment", "reference_name": data["id"]},
			fields=["user", "kind", "title", "href", "event", "da_id"],
		)
		self.assertEqual(len(note), 1)
		self.assertEqual(
			(note[0].user, note[0].kind, note[0].event, note[0].da_id, note[0].href),
			(data["agent"], "Assignment", "farmer.assigned", DA_ID, f"/farmers/{FARMER}"),
		)
		self.assertIn("Aster Mulugeta", note[0].title)

		listed = api.list_farmer_assignments(kebele="ET04-W01-K01", search="aster")["data"]
		self.assertEqual([a["id"] for a in listed["assignments"]], [data["id"]])
		self.assertEqual(listed["total"], 1)

	def test_refusals(self):
		cases = {
			"missing farmer": ({"farmer_id": ""}, "VALIDATION_ERROR"),
			"geo not one chain": ({"zone": "ET03-Z02"}, "VALIDATION_ERROR"),
			"agent not posted": ({**AMHARA, "farmer_id": "zztest-fa-farmer-2"}, "VALIDATION_ERROR"),
		}
		for label, (body, code) in cases.items():
			with self.subTest(label):
				self.assertEqual(self._create(**body).get("code"), code)

		self.assertEqual(self._create()["status"], "success")
		self.assertEqual(self._create().get("code"), "DUPLICATE_ENTRY")

	def test_supervisor_is_held_to_their_woreda(self):
		frappe.get_doc(
			{"doctype": "User", "email": SUP, "first_name": "FA Sup", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		frappe.get_doc("User", SUP).add_roles(C.ROLE_SUPERVISOR)
		frappe.get_doc(
			{"doctype": "User Permission", "user": SUP, "allow": "DA Woreda", "for_value": "ET04-W01"}
		).insert(ignore_permissions=True)
		amhara = {**AMHARA, "da_id": DA_ID_2, "farmer_id": "zztest-fa-farmer-3"}
		self.assertEqual(api.create_farmer_assignment(**amhara)["status"], "success")  # Administrator
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

		with as_user(SUP):
			self.assertEqual(self._create()["status"], "success")
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
			denied = api.create_farmer_assignment(**{**amhara, "farmer_id": "zztest-fa-farmer-4"})
			self.assertEqual(denied.get("code"), "PERMISSION_DENIED", denied)
			listed = api.list_farmer_assignments(farmer_id=("zztest-fa-farmer-3"))["data"]
			self.assertEqual(listed["total"], 0)  # the Amhara one is outside their Woreda
			self.assertEqual(api.list_farmer_assignments(farmer_id=FARMER)["data"]["total"], 1)
