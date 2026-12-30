"""The Workflows of patch create_approval_workflows, with the create hook.

Everything runs in the test transaction and is rolled back: the site's own Workflow is kept.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.patches.v1_0 import create_approval_workflows
from da_services.services import constants as C
from da_services.services import workflow_actions, workflow_levels
from da_services.tests.fixtures import as_user, ensure_doctype_schema

PCR = "DA Profile Change Request"
BROADCAST = "DA Broadcast"
SYNC = "da_services.services.profile.sync_approved_change"
DA, SUP, SUP_OTHER, ADMIN, EXEC, COMMS, DA_SUP, DA_EXEC = (
	f"pcrwf-{name}@da.local"
	for name in ("da", "sup", "sup-other", "admin", "exec", "comms", "da-sup", "da-exec")
)
ROLES = {
	DA: [C.ROLE_DA],
	SUP: [C.ROLE_SUPERVISOR],
	SUP_OTHER: [C.ROLE_SUPERVISOR],
	ADMIN: [C.ROLE_ADMIN],
	EXEC: [C.ROLE_EXECUTIVE],
	DA_EXEC: [C.ROLE_DA, C.ROLE_EXECUTIVE],
	COMMS: [C.ROLE_COMMS],
	DA_SUP: [C.ROLE_DA, C.ROLE_SUPERVISOR],
}
TEAMS = {DA: [DA], SUP: [SUP, DA], SUP_OTHER: [SUP_OTHER], DA_SUP: [DA_SUP], EXEC: [EXEC], COMMS: [COMMS]}
PENDING = ("Pending", "Pending")
WITH_ADMIN = ("Approved by Supervisor", "Pending")
APPROVED = ("Approved by Admin", "Approved")
NEW_WORKFLOWS = [config["name"] for config in create_approval_workflows.WORKFLOWS]


class TestApprovalWorkflows(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.reload_doc("DA Services", "doctype", "da_broadcast", force=True)
		ensure_doctype_schema(PCR)  # commits (schema): before any test row exists

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(self._rollback)
		commit = patch.object(frappe.db, "commit")  # nothing of this test may outlive it
		commit.start()
		self.addCleanup(commit.stop)
		for email, roles in ROLES.items():
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"username": email.split("@")[0],
					"send_welcome_email": 0,
					"roles": [{"role": role} for role in roles],
				}
			).insert(ignore_permissions=True)
			node = frappe.get_doc({"doctype": "DA Hierarchy", "user": user.name, "status": "Active"})
			node.name = user.name
			node.db_insert()  # no tree rebuild: the teams are given below
		for user, team in TEAMS.items():
			for member in team:
				frappe.get_doc(
					{"doctype": "User Permission", "user": user, "allow": "User", "for_value": member}
				).insert(ignore_permissions=True)
		for name in NEW_WORKFLOWS:  # a migrated site has them
			frappe.delete_doc("Workflow", name, force=True, ignore_missing=True)
		create_approval_workflows.execute()

	def _rollback(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self._clear_workflow_cache()
		for user in ROLES:
			frappe.clear_cache(user=user)

	def _clear_workflow_cache(self):
		for doctype in (PCR, BROADCAST):
			frappe.clear_cache(doctype=doctype)
		for name in NEW_WORKFLOWS:
			frappe.clear_document_cache("Workflow", name)

	def _create(self, creator, target):
		with as_user(creator):
			return (
				frappe.get_doc(
					{
						"doctype": PCR,
						"user": target,
						"da_hierarchy": target,
						"change_items": [
							{"section": "Contact", "action": "set", "property": "phone", "new_value": "2"}
						],
					}
				)
				.insert()
				.name
			)

	def _state(self, name):
		return frappe.db.get_value(PCR, name, ["workflow_state", "status"])

	def _act(self, user, name, action="approve"):
		with as_user(user):
			workflow_actions.apply_action(PCR, name, action)
		return self._state(name)

	def test_a_da_request_needs_their_supervisor_then_an_administrator(self):
		with patch(SYNC) as sync:
			name = self._create(DA, DA)
			self.assertEqual(self._state(name), PENDING)
			with self.assertRaises(frappe.ValidationError):
				self._act(ADMIN, name)
			with self.assertRaises(frappe.PermissionError):
				self._act(SUP_OTHER, name)
			self.assertEqual(self._act(SUP, name), WITH_ADMIN)
			sync.assert_not_called()
			self.assertEqual(self._act(ADMIN, name), APPROVED)
			sync.assert_called_once()

	def test_rejecting_ends_the_request_at_either_level(self):
		name = self._create(DA, DA)
		self.assertEqual(self._act(SUP, name, "reject")[1], "Rejected")
		name = self._create(SUP, SUP)
		self.assertEqual(self._act(ADMIN, name, "reject")[1], "Rejected")

	def test_a_supervisor_request_needs_only_an_administrator(self):
		with patch(SYNC) as sync:
			for creator, target, state in ((SUP, SUP, PENDING), (SUP, DA, WITH_ADMIN)):
				with self.subTest(target=target):
					name = self._create(creator, target)
					self.assertEqual(self._state(name), state)
					with self.assertRaises(frappe.ValidationError):
						self._act(SUP, name)
					self.assertEqual(self._act(ADMIN, name), APPROVED)
			self.assertEqual(sync.call_count, 2)

	def test_a_user_with_both_da_and_supervisor_roles_needs_an_administrator(self):
		with patch(SYNC):
			name = self._create(DA_SUP, DA_SUP)
			self.assertEqual(self._state(name)[1], "Pending")
			self.assertEqual(self._act(ADMIN, name), APPROVED)

	def test_administrator_executive_and_communications_requests_are_approved_on_create(self):
		pairs = [(EXEC, EXEC), (COMMS, COMMS)] + [(ADMIN, user) for user in (ADMIN, DA, SUP, EXEC, COMMS)]
		for creator, target in pairs:
			with self.subTest(creator=creator, target=target), patch(SYNC) as sync:
				name = self._create(creator, target)
				self.assertEqual(self._state(name), APPROVED)
				sync.assert_called_once()
				self.assertFalse(
					frappe.db.exists("Workflow Action", {"reference_name": name, "status": "Open"})
				)

	def test_a_registry_failure_refuses_an_auto_approved_create(self):
		with patch(SYNC, side_effect=frappe.ValidationError("refused")):
			with self.assertRaises(frappe.ValidationError):
				self._create(ADMIN, ADMIN)

	def _broadcast(self, sender):
		with as_user(sender):
			doc = frappe.get_doc(
				{"doctype": BROADCAST, "title": "Rain", "recipient_group": "Farmers", "sms": 1}
			).insert()
		return doc.name

	def _broadcast_status(self, name):
		return frappe.db.get_value(BROADCAST, name, "approval_status")

	def test_a_da_broadcast_needs_only_a_supervisor(self):
		for action, status in (("approve", "Approved"), ("reject", "Rejected")):
			with self.subTest(action=action):
				name = self._broadcast(DA)
				self.assertEqual(self._broadcast_status(name), "Pending")
				with as_user(ADMIN), self.assertRaises(frappe.ValidationError):
					workflow_actions.apply_action(BROADCAST, name, action)
				with as_user(SUP):
					workflow_actions.apply_action(BROADCAST, name, action)
				self.assertEqual(self._broadcast_status(name), status)
				self.assertTrue(frappe.db.exists("DA Notification", {"user": DA, "reference_name": name}))

	def test_other_senders_broadcasts_are_approved_on_create_without_a_notification(self):
		for sender in (SUP, ADMIN, COMMS, EXEC, DA_EXEC):
			with self.subTest(sender=sender):
				name = self._broadcast(sender)
				self.assertEqual(self._broadcast_status(name), "Approved")
				self.assertFalse(frappe.db.exists("Workflow Action", {"reference_name": name}))
				self.assertFalse(frappe.db.exists("DA Notification", {"reference_name": name}))

	def test_the_patch_keeps_the_earlier_workflow_and_the_decided_requests(self):
		with patch(SYNC):
			names = {status: self._create(DA, DA) for status in ("Approved", "Rejected", "Cancelled")}
		for status, name in names.items():
			frappe.db.set_value(PCR, name, {"status": status, "workflow_state": None})
		old = frappe.copy_doc(frappe.get_doc("Workflow", NEW_WORKFLOWS[0]))
		old.workflow_name = "PCR Earlier Workflow"
		old.insert()
		frappe.delete_doc("Workflow", NEW_WORKFLOWS[0], force=True)

		create_approval_workflows.execute()

		self.assertEqual(frappe.db.get_value("Workflow", old.name, "is_active"), 0)
		self.assertEqual(frappe.db.get_value("Workflow", NEW_WORKFLOWS[0], "is_active"), 1)
		self.assertEqual(self._state(names["Approved"]), APPROVED)
		state, status = self._state(names["Rejected"])  # MariaDB keeps a site's own letter case
		self.assertEqual((state.lower(), status), ("rejected by admin", "Rejected"))
		self.assertEqual(self._state(names["Cancelled"]), ("Cancelled", "Cancelled"))

	def test_only_the_da_services_module_is_approved_on_create(self):
		with patch.object(workflow_levels, "get_workflow_name", return_value=None) as lookup:
			for doctype in ("DA Position", "DA Clients", "ToDo"):  # DA Master, DA Settings, Frappe
				workflow_levels.approve_creator_level(frappe.new_doc(doctype))
			lookup.assert_not_called()
			workflow_levels.approve_creator_level(frappe.new_doc(BROADCAST))
			lookup.assert_called_once()
