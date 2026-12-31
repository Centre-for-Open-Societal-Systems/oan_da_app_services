"""GET /approvals (api/v1/workflow.py, services/workflow_actions.py)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.api.v1 import workflow as api
from da_services.services import constants as C
from da_services.services import workflow_actions as svc
from da_services.tests.fixtures import as_user, ensure_geo_masters, ensure_kebele_assignment

DA_ID = "ZZWF-000001"
SUP = "zztest-wf-sup@da.local"
KEBELE = "ET04-W01-K01"  # Bako 01
OTHER_KEBELE = "ET04-W01-K02"  # Bako 02


def _action(
	reference_doctype, reference_name, role, state="Pending Supervisor", status="Open", completed_by=None
):
	return (
		frappe.get_doc(
			{
				"doctype": "Workflow Action",
				"reference_doctype": reference_doctype,
				"reference_name": reference_name,
				"workflow_state": state,
				"status": status,
				"completed_by": completed_by,
				"permitted_roles": [{"role": role}],
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


class TestWorkflowActions(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		ensure_kebele_assignment(DA_ID, KEBELE)
		self.assignment = frappe.db.get_value("DA Kebele Assignment", {"da_id": DA_ID})
		self.da_user = frappe.db.get_value("DA Kebele Assignment", self.assignment, "user")
		if not frappe.db.exists("User", SUP):
			frappe.get_doc(
				{"doctype": "User", "email": SUP, "first_name": "WF Sup", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
			frappe.get_doc("User", SUP).add_roles(C.ROLE_SUPERVISOR)
		self.sup_action = _action("DA Kebele Assignment", self.assignment, C.ROLE_SUPERVISOR)
		self.admin_action = _action(
			"DA Kebele Assignment", self.assignment, C.ROLE_ADMIN, "Pending Administrator"
		)
		self.done_action = _action(
			"DA Kebele Assignment", self.assignment, C.ROLE_SUPERVISOR, "Applied", status="Completed"
		)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Workflow Action", {"reference_name": self.assignment})
		frappe.db.delete("DA Kebele Assignment", {"da_id": DA_ID})

	def _items(self, **query):
		out = api.list_workflow_actions(reference_doctype="DA Kebele Assignment", **query)
		self.assertEqual(out["status"], "success", out)
		return {i["name"]: i for i in out["data"]}, out["meta"]

	def test_the_caller_sees_the_open_actions_of_their_roles(self):
		with as_user(SUP):
			items, meta = self._items()
		self.assertIn(self.sup_action, items)
		self.assertNotIn(self.admin_action, items)  # another role's
		self.assertNotIn(self.done_action, items)  # completed
		self.assertEqual(meta["total"], len(items))

	def test_only_the_workflow_action_fields_are_returned(self):
		with as_user(SUP):
			item = self._items()[0][self.sup_action]
		self.assertEqual(
			set(item),
			{
				"name",
				"reference_doctype",
				"reference_name",
				"workflow_state",
				"status",
				"user",
				"completed_by",
				"completed_by_role",
				"owner",
				"owner_full_name",
				"creation",
				"modified",
			},
		)
		# The actions were inserted as Administrator.
		self.assertEqual(
			(item["owner"], item["owner_full_name"]),
			("Administrator", frappe.db.get_value("User", "Administrator", "full_name") or "Administrator"),
		)
		self.assertEqual(
			(item["reference_doctype"], item["reference_name"], item["workflow_state"], item["status"]),
			("DA Kebele Assignment", self.assignment, "Pending Supervisor", "Open"),
		)
		self.assertTrue(item["creation"])

	def test_administrator_filters_by_status_and_state(self):
		items, _meta = self._items(status="all")
		self.assertTrue({self.sup_action, self.admin_action, self.done_action} <= set(items))
		items, _meta = self._items(status="Completed")
		self.assertEqual(set(items) & {self.sup_action, self.done_action}, {self.done_action})
		items, _meta = self._items(workflow_state="Pending Administrator")
		self.assertIn(self.admin_action, items)
		self.assertNotIn(self.sup_action, items)
		self.assertEqual(api.list_workflow_actions(status="Nope")["code"], "VALIDATION_ERROR")

	def test_a_non_administrator_sees_the_completed_actions_they_completed(self):
		mine = _action(
			"DA Kebele Assignment", self.assignment, C.ROLE_SUPERVISOR, "Applied", "Completed", SUP
		)
		with as_user(SUP):
			items, meta = self._items(status="Completed")
		self.assertIn(mine, items)
		self.assertNotIn(self.done_action, items)  # completed by someone else
		self.assertNotIn(self.sup_action, items)  # open
		self.assertEqual(meta["total"], len(items))

		with as_user(SUP):
			items, meta = self._items(status="all")
		self.assertTrue({self.sup_action, mine} <= set(items))  # my roles' Open + my Completed
		self.assertFalse({self.admin_action, self.done_action} & set(items))
		self.assertEqual(meta["total"], len(items))

		with as_user(SUP):  # the other filters still apply
			out = api.list_workflow_actions(status="Completed", reference_doctype="Note")
		self.assertNotIn(mine, {i["name"] for i in out["data"]})

	def _restrict_sup_to(self, kebele):
		permission = frappe.get_doc(
			{"doctype": "User Permission", "user": SUP, "allow": "DA Kebele", "for_value": kebele}
		).insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc, "User Permission", permission.name, ignore_permissions=True, force=True
		)

	def test_open_actions_on_documents_outside_the_callers_area_are_hidden(self):
		mine = _action(
			"DA Kebele Assignment", self.assignment, C.ROLE_SUPERVISOR, "Applied", "Completed", SUP
		)
		self._restrict_sup_to(OTHER_KEBELE)
		with as_user(SUP):
			items, meta = self._items()
			self.assertNotIn(self.sup_action, items)
			self.assertEqual(meta["total"], len(items))
			items, meta = self._items(status="all")
		self.assertNotIn(self.sup_action, items)
		self.assertIn(mine, items)  # what they completed stays in their history
		self.assertEqual(meta["total"], len(items))

	def test_open_actions_on_documents_in_the_callers_area_are_listed(self):
		self._restrict_sup_to(KEBELE)
		for status in ("Open", "all"):
			with self.subTest(status), as_user(SUP):
				items, meta = self._items(status=status)
				self.assertIn(self.sup_action, items)
				self.assertEqual(meta["total"], len(items))

	def test_open_actions_on_a_doctype_the_caller_cannot_read_are_hidden(self):
		self.assertFalse(frappe.has_permission("User Type", "read", user=SUP))
		unreadable = _action("User Type", "System User", C.ROLE_SUPERVISOR)
		self.addCleanup(frappe.db.delete, "Workflow Action", {"name": unreadable})
		for status in ("Open", "all"):
			with self.subTest(status), as_user(SUP):
				out = api.list_workflow_actions(status=status, limit=500)
				self.assertEqual(out["status"], "success", out)  # not a 403 for the whole inbox
				names = {i["name"] for i in out["data"]}
				self.assertNotIn(unreadable, names)
				self.assertIn(self.sup_action, names)

	def test_open_actions_on_documents_with_a_numeric_name_are_listed(self):
		# An autoincrement name is a bigint: PostgreSQL (CI) refuses to compare it with reference_name.
		doctype = "DA Password Reset OTP"
		frappe.get_doc("User", SUP).add_roles("System Manager")  # the role that reads it
		self.addCleanup(lambda: frappe.get_doc("User", SUP).remove_roles("System Manager"))
		otp = frappe.get_doc({"doctype": doctype, "user": SUP, "otp_hash": "zztest"}).insert(
			ignore_permissions=True
		)
		self.addCleanup(frappe.db.delete, doctype, {"name": otp.name})
		action = _action(doctype, str(otp.name), C.ROLE_SUPERVISOR)
		self.addCleanup(frappe.db.delete, "Workflow Action", {"name": action})
		for status in ("Open", "all"):
			with self.subTest(status), as_user(SUP):
				out = api.list_workflow_actions(status=status, reference_doctype=doctype)
				self.assertEqual(out["status"], "success", out)
				self.assertEqual([i["name"] for i in out["data"]], [action])
				self.assertEqual(out["meta"]["total"], 1)

	def test_a_user_without_desk_access_is_refused(self):
		with as_user(self.da_user):
			out = api.list_workflow_actions()
		self.assertEqual(out.get("code"), "PERMISSION_DENIED", out)
		with as_user(self.da_user):  # the Completed path keeps the same DocPerm gate
			out = api.list_workflow_actions(status="Completed")
		self.assertEqual(out.get("code"), "PERMISSION_DENIED", out)


# -- POST /approvals/action and /approvals/bulk_action ---------------------------------------

WF = "ZZTest Note Approval"
WF_FIELD = "zz_approval_state"
PENDING, APPROVED, REJECTED = "ZZ Pending", "ZZ Approved", "ZZ Rejected"


def _ensure_note_workflow():
	"""A workflow on Note: ZZ Pending --Approve/Reject (Supervisor)--> ZZ Approved / ZZ Rejected."""
	for state in (PENDING, APPROVED, REJECTED):
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert(
				ignore_permissions=True
			)
	for action in ("Approve", "Reject"):
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
				ignore_permissions=True
			)
	if frappe.db.exists("Workflow", WF):
		return
	frappe.get_doc(
		{
			"doctype": "Workflow",
			"workflow_name": WF,
			"document_type": "Note",
			"workflow_state_field": WF_FIELD,
			"is_active": 1,
			"send_email_alert": 0,
			"states": [
				{"state": PENDING, "doc_status": "0", "allow_edit": "Desk User"},
				{"state": APPROVED, "doc_status": "0", "allow_edit": "System Manager"},
				{"state": REJECTED, "doc_status": "0", "allow_edit": "System Manager"},
			],
			"transitions": [
				{
					"state": PENDING,
					"action": "Approve",
					"next_state": APPROVED,
					"allowed": C.ROLE_SUPERVISOR,
					"allow_self_approval": 1,
				},
				{
					"state": PENDING,
					"action": "Reject",
					"next_state": REJECTED,
					"allowed": C.ROLE_SUPERVISOR,
					"allow_self_approval": 1,
				},
			],
		}
	).insert(ignore_permissions=True)


def _drop_note_workflow():
	frappe.db.delete("Note", {"title": ("like", "zztest-wf-%")})
	frappe.db.delete("Comment", {"reference_doctype": "Note", "content": ("like", "zztest remark%")})
	if frappe.db.exists("Workflow", WF):
		frappe.delete_doc("Workflow", WF, ignore_permissions=True, force=True)
	if frappe.db.exists("Custom Field", {"dt": "Note", "fieldname": WF_FIELD}):
		frappe.delete_doc(
			"Custom Field",
			frappe.db.get_value("Custom Field", {"dt": "Note", "fieldname": WF_FIELD}),
			ignore_permissions=True,
			force=True,
		)
	for state in (PENDING, APPROVED, REJECTED):
		if frappe.db.exists("Workflow State", state):
			frappe.delete_doc("Workflow State", state, ignore_permissions=True, force=True)
	frappe.clear_cache(doctype="Note")
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


class TestApprovalActions(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_drop_note_workflow()
		self.addCleanup(_drop_note_workflow)
		_ensure_note_workflow()
		if not frappe.db.exists("User", SUP):
			frappe.get_doc(
				{"doctype": "User", "email": SUP, "first_name": "WF Sup", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
			frappe.get_doc("User", SUP).add_roles(C.ROLE_SUPERVISOR)
		# Notes made by Administrator: the Supervisor may read them but not write them.
		self.notes = [
			frappe.get_doc({"doctype": "Note", "title": f"zztest-wf-{i}", "public": 1}).insert().name
			for i in range(3)
		]
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _state(self, name):
		return frappe.db.get_value("Note", name, WF_FIELD)

	def _remarks(self, name):
		return frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Note", "reference_name": name, "comment_type": "Comment"},
			pluck="content",
		)

	def test_action_hands_the_caller_credentials_to_the_save(self):
		real_apply = svc.apply_workflow
		seen = []

		def spy(doc, action):
			seen.append(doc.flags.get("caller_credentials"))
			return real_apply(doc, action)

		with (
			as_user(SUP),
			patch.object(api, "caller_credentials", return_value=("tok", "csrf")),
			patch.object(svc, "apply_workflow", spy),
		):
			out = api.apply_action(
				update_action="approve", reference_doctype="Note", reference_name=self.notes[0]
			)
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(seen, [("tok", "csrf")])

	def test_approve_moves_the_state_and_adds_the_remark(self):
		self.assertEqual(self._state(self.notes[0]), PENDING)
		with as_user(SUP):
			out = api.apply_action(
				update_action="Approve",  # matched ignoring case
				reference_doctype="Note",
				reference_name=self.notes[0],
				remark="zztest remark: looks right",
			)
		self.assertEqual(out["status"], "success", out)
		self.assertEqual((out["data"]["action"], out["data"]["workflow_state"]), ("Approve", APPROVED))
		self.assertEqual(self._state(self.notes[0]), APPROVED)
		self.assertIn("zztest remark: looks right", self._remarks(self.notes[0]))
		# Frappe's own Workflow comment for the trail
		self.assertTrue(
			frappe.db.exists(
				"Comment", {"reference_name": self.notes[0], "comment_type": "Workflow", "content": APPROVED}
			)
		)

	def test_get_document_returns_the_document_its_actions_and_history(self):
		with as_user(SUP):
			api.apply_action(
				update_action="approve",
				reference_doctype="Note",
				reference_name=self.notes[1],
				remark="zztest remark: detail",
			)
			pending = api.get_document(reference_doctype="Note", reference_name=self.notes[0])
			approved = api.get_document(reference_doctype="Note", reference_name=self.notes[1])
		self.assertEqual(pending["status"], "success", pending)
		data = pending["data"]
		self.assertEqual((data["reference_name"], data["workflow_state"]), (self.notes[0], PENDING))
		self.assertEqual(data["actions"], ["Approve", "Reject"])
		self.assertEqual(data["document"]["title"], "zztest-wf-0")
		self.assertEqual(data["history"], [])

		data = approved["data"]
		self.assertEqual((data["workflow_state"], data["actions"]), (APPROVED, []))
		history = {(h["type"], h["content"]) for h in data["history"]}
		self.assertIn(("Workflow", APPROVED), history)
		self.assertIn(("Comment", "zztest remark: detail"), history)
		self.assertTrue(all(h["by"] == SUP and h["by_full_name"] for h in data["history"]))

	def test_get_document_refusals(self):
		with as_user(SUP):
			missing = api.get_document(reference_doctype="Note", reference_name="zz-no-such-note")
			no_workflow = api.get_document(reference_doctype="ToDo", reference_name=self.notes[0])
		self.assertEqual(missing.get("code"), "NOT_FOUND", missing)
		self.assertEqual(no_workflow.get("code"), "VALIDATION_ERROR", no_workflow)

	def test_refusals(self):
		cases = {
			"unknown action": ({"update_action": "publish"}, "VALIDATION_ERROR"),
			"no workflow": ({"reference_doctype": "ToDo"}, "VALIDATION_ERROR"),
			"missing document": ({"reference_name": "zz-no-such-note"}, "NOT_FOUND"),
		}
		for label, (body, code) in cases.items():
			with self.subTest(label), as_user(SUP):
				out = api.apply_action(
					**{
						"update_action": "reject",
						"reference_doctype": "Note",
						"reference_name": self.notes[0],
						**body,
					}
				)
				self.assertEqual(out.get("code"), code, out)
		# A role without the transition (Executive) cannot act. Executive is added first so the
		# user keeps desk access (read on Note): without any desk role they would get 403 instead.
		with as_user("Administrator"):
			user = frappe.get_doc("User", SUP)
			user.add_roles(C.ROLE_EXECUTIVE)
			user.remove_roles(C.ROLE_SUPERVISOR)
		try:
			with as_user(SUP):
				out = api.apply_action(
					update_action="approve", reference_doctype="Note", reference_name=self.notes[0]
				)
			self.assertEqual(out.get("code"), "VALIDATION_ERROR", out)
		finally:
			user = frappe.get_doc("User", SUP)
			user.add_roles(C.ROLE_SUPERVISOR)
			user.remove_roles(C.ROLE_EXECUTIVE)
		self.assertEqual(self._state(self.notes[0]), PENDING)

	def test_a_user_who_cannot_read_the_document_is_refused(self):
		# A Development Agent has no desk access: no read on Note.
		da = "zztest-wf-da@da.local"
		if not frappe.db.exists("User", da):
			frappe.get_doc(
				{"doctype": "User", "email": da, "first_name": "WF DA", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
			frappe.get_doc("User", da).add_roles(C.ROLE_DA)
		self.addCleanup(lambda: frappe.delete_doc("User", da, ignore_permissions=True, force=True))
		with as_user(da):
			out = api.apply_action(
				update_action="approve", reference_doctype="Note", reference_name=self.notes[0]
			)
		self.assertEqual(out.get("code"), "PERMISSION_DENIED", out)
		self.assertEqual(self._state(self.notes[0]), PENDING)
		with as_user(da):
			out = api.get_document(reference_doctype="Note", reference_name=self.notes[0])
		self.assertEqual(out.get("code"), "PERMISSION_DENIED", out)

	def test_bulk_applies_each_and_reports_the_failures(self):
		with as_user(SUP):
			api.apply_action(update_action="approve", reference_doctype="Note", reference_name=self.notes[2])
			out = api.apply_bulk_action(
				update_action="reject",
				documents=[
					{"reference_doctype": "Note", "reference_name": self.notes[0]},
					{"reference_doctype": "Note", "reference_name": self.notes[1]},
					{"reference_doctype": "Note", "reference_name": self.notes[2]},  # already approved
					{"reference_doctype": "Note", "reference_name": self.notes[0]},  # repeated: once
				],
				remark="zztest remark: bulk",
			)
		self.assertEqual(out["status"], "success", out)
		data = out["data"]
		self.assertEqual(data["summary"], {"total": 3, "succeeded": 2, "failed": 1})
		self.assertEqual([f["reference_name"] for f in data["failed"]], [self.notes[2]])
		self.assertEqual(data["failed"][0]["code"], "VALIDATION_ERROR")
		self.assertEqual((self._state(self.notes[0]), self._state(self.notes[1])), (REJECTED, REJECTED))
		self.assertEqual(self._state(self.notes[2]), APPROVED)
		self.assertIn("zztest remark: bulk", self._remarks(self.notes[1]))
		self.assertNotIn("zztest remark: bulk", self._remarks(self.notes[2]))  # rolled back

	def test_bulk_refuses_an_unknown_action_or_too_many(self):
		with as_user(SUP):
			self.assertEqual(
				api.apply_bulk_action(update_action="x", documents=[{"reference_doctype": "Note"}])["code"],
				"VALIDATION_ERROR",
			)
			too_many = [{"reference_doctype": "Note", "reference_name": str(i)} for i in range(51)]
			self.assertEqual(
				api.apply_bulk_action(update_action="approve", documents=too_many)["code"], "VALIDATION_ERROR"
			)
