"""The Workflow of patch create_kebele_assignment_workflow, with the create hook.

Everything runs in the test transaction and is rolled back: the site's own Workflow is kept.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from da_services.api.v1 import workflow as approvals_api
from da_services.integrations.da_registry import client as registry_client
from da_services.integrations.da_registry.http import HttpDARegistryClient
from da_services.integrations.da_registry.schemas import IntegrationResult
from da_services.patches.v1_0 import create_kebele_assignment_workflow as workflow_patch
from da_services.services import constants as C
from da_services.services import workflow_actions
from da_services.tests.da_registry_mock import MockDARegistryClient
from da_services.tests.fixtures import (
	as_user,
	ensure_da_user,
	ensure_geo_masters,
	insert_kebele_assignment,
)

DOCTYPE = workflow_patch.DOCTYPE
CONTROLLER = "da_services.da_services.doctype.da_kebele_assignment.da_kebele_assignment"
WORKFLOW = workflow_patch.WORKFLOW["name"]
SUP, ADMIN = "kaswf-sup@da.local", "kaswf-admin@da.local"
ROLES = {SUP: C.ROLE_SUPERVISOR, ADMIN: C.ROLE_ADMIN}
KEBELE_A, KEBELE_B, KEBELE_C = "ET04-W01-K01", "ET04-W01-K02", "ET04-W01-K03"


class TestKebeleAssignmentWorkflow(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(self._rollback)
		commit = patch.object(frappe.db, "commit")  # nothing of this test may outlive it
		commit.start()
		self.addCleanup(commit.stop)
		MockDARegistryClient.reset()
		ensure_geo_masters()
		for email, role in ROLES.items():
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
					"roles": [{"role": role}],
				}
			).insert(ignore_permissions=True)
		self.da = ensure_da_user("DA-000001")
		frappe.db.delete(DOCTYPE, {"user": self.da})
		frappe.delete_doc("Workflow", WORKFLOW, force=True, ignore_missing=True)  # a migrated site has it
		workflow_patch.execute()

	def _rollback(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		MockDARegistryClient.reset()
		frappe.clear_cache(doctype=DOCTYPE)
		frappe.clear_document_cache("Workflow", WORKFLOW)
		for user in ROLES:
			frappe.clear_cache(user=user)

	def _values(self, kebele, **values):
		return {"user": self.da, "kebele": kebele, "effective_date": today(), "mode": "Automatic", **values}

	def _propose(self, creator, kebele=KEBELE_B):
		with as_user(creator):
			return frappe.get_doc({"doctype": DOCTYPE, **self._values(kebele)}).insert().name

	def _states(self, name):
		return frappe.db.get_value(DOCTYPE, name, ["workflow_state", "state"])

	def _open_actions(self, name):
		return frappe.db.count(
			"Workflow Action", {"reference_doctype": DOCTYPE, "reference_name": name, "status": "Open"}
		)

	def _in_force(self):
		"""A posting in force, from the DA Registry sync."""
		return insert_kebele_assignment(
			self._values(KEBELE_A, state="Effective", is_system_generated=1), ignore_permissions=True
		).name

	def test_a_supervisors_assignment_waits_for_an_admin(self):
		current = self._in_force()
		name = self._propose(SUP)
		self.assertEqual(self._states(name), ("Pending", "Proposed"))
		self.assertEqual(self._open_actions(name), 1)
		with as_user(SUP), self.assertRaises(frappe.ValidationError):
			workflow_actions.apply_action(DOCTYPE, name, "approve")
		self.assertEqual(MockDARegistryClient.shared().pushed, [])

		with as_user(ADMIN):
			workflow_actions.apply_action(DOCTYPE, name, "approve")
		self.assertEqual(self._states(name), ("Approved", "Effective"))
		self.assertEqual(self._states(current), ("Superseded", "Superseded"))
		self.assertEqual(self._open_actions(name), 0)
		self.assertEqual(len(MockDARegistryClient.shared().pushed), 1)

	def test_an_approval_sends_the_kebele_with_the_admins_token(self):
		"""POST /approvals/action with the real registry client: only its HTTP call is replaced."""
		name = self._propose(SUP)
		sent = []

		def post(client, path, payload, **kwargs):
			sent.append((path, payload, client._credentials()))
			return {"response_payload": {"change_request_id": "CR-1", "approval_status": "PENDING"}}

		headers = {"Authorization": "Bearer admin-token", "X-CSRF-Token": "admin-csrf"}
		client = HttpDARegistryClient("https://registry.test", register_id="REG", tab_id="TAB")
		with (
			as_user(ADMIN),
			patch.object(registry_client, "test_double", None),
			patch.object(HttpDARegistryClient, "from_conf", return_value=client),
			patch.object(HttpDARegistryClient, "_find_internal_id", return_value="REC-1"),
			patch.object(HttpDARegistryClient, "_post", autospec=True, side_effect=post),
			patch(f"{CONTROLLER}.build_geo_chain", return_value={"lowest_level_value_id": KEBELE_B}),
			patch(
				"frappe.get_request_header", side_effect=lambda key, default=None: headers.get(key, default)
			),
		):
			out = approvals_api.apply_action(
				update_action="approve", reference_doctype=DOCTYPE, reference_name=name
			)
		self.assertEqual(out["status"], "success", out)
		[(path, payload, credentials)] = sent
		self.assertEqual(path, "/change-requests/create_change_request")
		self.assertIn(KEBELE_B, frappe.as_json(payload["change_payload"]))
		self.assertEqual(credentials, ("admin-token", "admin-csrf"))
		self.assertEqual(self._states(name), ("Approved", "Effective"))
		self.assertEqual(
			frappe.db.get_value(DOCTYPE, name, ["registry_sync_state", "registry_reference"]),
			("Accepted", "CR-1"),
		)

	def test_a_registry_refusal_leaves_the_assignment_pending(self):
		name = self._propose(SUP)
		refused = IntegrationResult(accepted=False, message="DA is locked")
		with as_user(ADMIN), patch.object(MockDARegistryClient, "push_profile_update", return_value=refused):
			out = workflow_actions.apply_bulk_action(
				[{"reference_doctype": DOCTYPE, "reference_name": name}], "approve"
			)
		self.assertIn("DA is locked", out["failed"][0]["error"])
		self.assertEqual(self._states(name), ("Pending", "Proposed"))
		self.assertEqual(self._open_actions(name), 1)

	def test_a_reject_keeps_the_posting_in_force(self):
		current = self._in_force()
		name = self._propose(SUP)
		with as_user(ADMIN):
			workflow_actions.apply_action(DOCTYPE, name, "reject")
		self.assertEqual(self._states(name), ("Rejected", "Superseded"))
		self.assertEqual(self._states(current), ("Approved", "Effective"))

	def test_an_admins_own_assignment_is_approved_and_sent_once(self):
		current = self._in_force()
		name = self._propose(ADMIN)
		self.assertEqual(self._states(name), ("Approved", "Effective"))
		self.assertEqual(self._states(current), ("Superseded", "Superseded"))
		self.assertEqual(self._open_actions(name), 0)
		self.assertEqual(len(MockDARegistryClient.shared().pushed), 1)

	def test_a_system_generated_assignment_is_approved_in_any_session(self):
		for session in ("Guest", SUP, "Administrator"):
			with self.subTest(session=session), as_user(session):
				name = self._in_force()
				self.assertEqual(self._states(name), ("Approved", "Effective"))
				self.assertEqual(self._open_actions(name), 0)

	def test_a_replaced_assignment_can_no_longer_be_approved(self):
		first = self._propose(SUP)
		second = self._propose(SUP, KEBELE_C)
		self.assertEqual(self._states(first), ("Superseded", "Superseded"))
		self.assertEqual((self._open_actions(first), self._open_actions(second)), (0, 1))
		with as_user(ADMIN), self.assertRaises(frappe.ValidationError):
			workflow_actions.apply_action(DOCTYPE, first, "approve")

	def test_the_patch_gives_existing_rows_the_state_of_their_decision(self):
		rows = {}
		for state in ("Proposed", "Flagged", "Effective", "Superseded"):
			doc = frappe.get_doc({"doctype": DOCTYPE, "name": f"KASWF-{state}", **self._values(KEBELE_A)})
			doc.update({"state": state, "da_id": "DA-000001", "workflow_state": "Applied"})
			doc.db_insert()
			rows[state] = doc.name
		frappe.delete_doc("Workflow", WORKFLOW, force=True)
		workflow_patch.execute()
		self.assertEqual(
			{state: self._states(name)[0] for state, name in rows.items()},
			{
				"Proposed": "Pending",
				"Flagged": "Pending",
				"Effective": "Approved",
				"Superseded": "Superseded",
			},
		)
