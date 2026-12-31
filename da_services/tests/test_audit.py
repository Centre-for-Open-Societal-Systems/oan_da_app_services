"""Audit log: denials and RBAC changes are recorded; rows are immutable."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from da_services.services import constants as C
from da_services.tests.fixtures import ensure_geo_masters
from da_services.utils import audit

SUP = "test-sup-audit@da.local"
NO_ROLE = "test-norole-audit@da.local"  # never granted anything


def _user(email):
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = "Audit Sup"
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	return email


def _events(**filters):
	return frappe.get_all(
		"DA Audit Event",
		filters=filters,
		fields=["name", "action", "decision", "entity_name", "reason", "details", "user"],
		order_by="creation desc",
	)


class TestAudit(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.delete("DA RBAC Assignment")
		# The table is append-only (no delete permission, on_trash refuses), so test cleanup
		# deletes straight from the database; same pattern as test_role_matrix.tearDown.
		frappe.db.delete("DA Audit Event")
		ensure_geo_masters()  # RBAC scope Links (ET04 / ET04-W01); test_geo_master_sync empties them
		_user(SUP)
		_user(NO_ROLE)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_assignment_lifecycle_is_audited(self):
		doc = frappe.get_doc(
			{
				"doctype": "DA RBAC Assignment",
				"user": SUP,
				"role": C.ROLE_SUPERVISOR,
				"region_scope": "ET04",
				"woreda_scope": "ET04-W01",
				"effective_from": today(),
			}
		).insert()
		created = _events(action=audit.RBAC_CREATED, entity_name=doc.name)
		self.assertEqual(len(created), 1)
		self.assertEqual(created[0].user, "Administrator")

		doc.woreda_scope = "ET04-W02"
		doc.save()
		updated = _events(action=audit.RBAC_UPDATED, entity_name=doc.name)
		self.assertEqual(len(updated), 1)
		# A JSON column reads back as a string on MariaDB and as a dict on PostgreSQL.
		self.assertIn("ET04-W02", frappe.as_json(updated[0].details))

		doc.active = 0
		doc.save()
		self.assertEqual(len(_events(action=audit.RBAC_REVOKED, entity_name=doc.name)), 1)

	def test_missing_permission_denial_is_audited(self):
		# A gate on a doctype the user has no role permission for (Role Permission Manager).
		from da_services.services import rbac_service

		frappe.set_user(NO_ROLE)
		with self.assertRaises(frappe.PermissionError):
			rbac_service.create_assignment(NO_ROLE, C.ROLE_DA)
		frappe.set_user("Administrator")
		denied = _events(action=audit.ACCESS_DENIED, decision="denied")
		self.assertEqual(denied[0].reason, "missing permission")

	def test_audit_rows_cannot_be_edited_or_deleted(self):
		name = audit.record("test.event", entity_type="Test", entity_name="x")
		doc = frappe.get_doc("DA Audit Event", name)
		doc.reason = "tampered"
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc("DA Audit Event", name, ignore_permissions=True)
		self.assertTrue(frappe.db.exists("DA Audit Event", name))

	def test_no_role_may_create_audit_rows_through_permissions(self):
		for role in (C.ROLE_ADMIN, "System Manager", C.ROLE_SUPERVISOR):
			perms = frappe.get_meta("DA Audit Event").get("permissions", {"role": role})
			for p in perms:
				self.assertFalse(p.create or p.write or p.delete, role)

	def test_denial_inside_a_request_is_deferred_and_flushed(self):
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		old = getattr(frappe.local, "request", None)
		frappe.local.request = Request(EnvironBuilder(path="/api/v1/da-services/me").get_environ())
		frappe.local.da_audit_pending = []  # denials queued by earlier tests in this process are not ours
		try:
			from da_services.services import rbac_service

			frappe.set_user(NO_ROLE)  # no role permission on DA RBAC Assignment
			with self.assertRaises(frappe.PermissionError):
				rbac_service.create_assignment(NO_ROLE, C.ROLE_DA)
			frappe.set_user("Administrator")
			self.assertEqual(_events(action=audit.ACCESS_DENIED), [])  # queued, not written
			self.assertEqual(len(frappe.local.da_audit_pending), 1)
			audit.flush()
			self.assertEqual(len(_events(action=audit.ACCESS_DENIED)), 1)
			self.assertEqual(_events(action=audit.ACCESS_DENIED)[0].get("details") is not None, True)
		finally:
			frappe.local.request = old
