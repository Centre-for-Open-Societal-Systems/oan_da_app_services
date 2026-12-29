"""DA profile change requests on the Desk model (FSD 3.7).

The DA Registry owns the DA record; every edit is a ``DA Profile Change Request`` whose
parent names the DA (``user``, with ``da_id`` fetched from the user) and whose child
``change_items`` carry FE-owned ``old`` / ``new`` (original_value / new_value). A Woreda
Supervisor asks for a change on a DA of their Woreda; an OAN Administrator approves or
rejects it via Desk Workflow. The statuses are Pending, Approved, Rejected and Cancelled.

Approving syncs to the DA Registry before status becomes Approved (reuse document_id;
failure keeps the row Pending).
"""

from datetime import date
from unittest.mock import patch

import frappe
from frappe.model.workflow import WorkflowPermissionError, get_workflow_name
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from da_services.api.v1 import profile_self as api
from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root
from da_services.da_services.doctype.da_profile_change_request.da_profile_change_request import (
	APPROVED,
	CANCELLED,
	PENDING,
	REJECTED,
)
from da_services.integrations.da_registry.schemas import IntegrationResult
from da_services.services import constants as C
from da_services.services import profile as svc
from da_services.services import profile_fields
from da_services.tests.da_registry_mock import MockDARegistryClient
from da_services.tests.fixtures import (
	as_user,
	da_registry_settings,
	ensure_doctype_schema,
	ensure_geo_masters,
	set_da_registry_id,
	set_username,
)

# Enough for check_file sniff (not a full image decoder).
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


DA1 = "pcr-da1@da.local"  # DA-000001, ET04 / ET04-Z01 / ET04-W01, Kebele ET04-W01-K03
DA4 = "pcr-da4@da.local"  # DA-000004, ET03 / ET03-W02 (the person a DA reports to)
SUP = "pcr-sup@da.local"  # Supervisor of ET04-W01
SUP_OTHER = "pcr-sup-other@da.local"  # Supervisor of ET03-W02
EXEC = "pcr-exec@da.local"  # Executive of ET04
ADMIN = "pcr-admin@da.local"  # OAN Administrator (decides, never supervises a Woreda)
SUP_ADMIN = "pcr-supadmin@da.local"  # Supervisor of ET04-W01 who is also an OAN Administrator
COMMS = "pcr-comms@da.local"  # Communications Officer
TEST_USERS = (DA1, DA4, SUP, SUP_OTHER, EXEC, ADMIN, SUP_ADMIN, COMMS)
TEST_DAS = ("DA-000001", "DA-000004")  # mock registry fixtures
PCR = "DA Profile Change Request"
AUTO_POSITION = "ZZ_PCR_AUTO_APPROVE"
AUTO_WORKFLOW = "ZZTest PCR Approval"


def _chg(prop, old, new):
	return {"property": prop, "old": old, "new": new}


def _group0(data: dict) -> dict:
	"""First section group from a grouped ``changes`` response."""
	return (data.get("changes") or [{}])[0]


def _prop0(data: dict) -> dict:
	"""First property change of the first section group."""
	return (_group0(data).get("changes") or [{}])[0]


def _contact(**kwargs):
	"""FE Contact update body (legacy single-section shape; defaults match mock DA-000001)."""
	body = {
		"section": "Contact",
		"action": "update",
		"changes": [
			_chg("mobile", "+251911000001", "+251911999888"),
			_chg("email", None, "abebe@moa.gov.et"),
		],
		"reason": "New SIM",
		"user_id": DA1,
	}
	body.update(kwargs)
	return body


def _clean():
	"""Remove only what these tests create: never empty a table (a dev site holds real grants)."""
	requests = frappe.get_all(PCR, filters={"da_id": ("in", TEST_DAS)}, pluck="name")
	if requests:
		frappe.db.delete("DA Notification", {"reference_doctype": PCR, "reference_name": ("in", requests)})
		frappe.db.delete("Workflow Action", {"reference_doctype": PCR, "reference_name": ("in", requests)})
		for name in frappe.get_all(
			"File", filters={"attached_to_doctype": PCR, "attached_to_name": ("in", requests)}, pluck="name"
		):
			frappe.delete_doc("File", name, ignore_permissions=True, force=True)  # the file on disk too
		# Child change items are not removed by deleting the parent rows below.
		frappe.db.delete("DA Profile Change Item", {"parent": ("in", requests)})
	frappe.db.delete("DA Certificate", {"da_id": ("in", TEST_DAS)})
	frappe.db.delete("DA Notification", {"user": ("in", TEST_USERS)})
	frappe.db.delete(PCR, {"da_id": ("in", TEST_DAS)})
	frappe.db.delete("DA RBAC Assignment", {"user": ("in", TEST_USERS)})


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
	return doc.name


class TestProfileChangeRequest(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_doctype_schema("DA Profile Change Request", "DA Profile Change Item")
		others = frappe.get_all(
			"DA RBAC Assignment",
			filters={"da_id": ("in", TEST_DAS), "user": ("not in", TEST_USERS), "active": 1},
			pluck="user",
		)
		if [u for u in others if not str(u).endswith("@da.local")]:
			# A fixture DA-ID bound to a real user here would mean these tests touch their rows.
			self.skipTest(f"Fixture DA-IDs {TEST_DAS} are bound to other users here; run on a test site.")
		_clean()
		MockDARegistryClient.reset()
		# Approve sync builds registry payloads via mapper section_id() → get_config().
		cm = da_registry_settings("https://staff-da.example", "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3f90")
		cm.__enter__()
		self.addCleanup(cm.__exit__, None, None, None)
		# A Woreda scope becomes the User Permission that _supervises reads, so the masters the
		# scope links to must exist before the grants are created.
		ensure_geo_masters()
		# designation Link target for reports_to / hierarchy saves (keep for the whole class).
		if not frappe.db.exists("DA Position", "SUPERVISOR"):
			frappe.get_doc(
				{
					"doctype": "DA Position",
					"position_code": "SUPERVISOR",
					"position_name": "Supervisor",
					"is_development_agent": 0,
				}
			).insert(ignore_permissions=True)
		_user(DA1, [C.ROLE_DA])
		_user(DA4, [C.ROLE_DA])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(SUP_OTHER, [C.ROLE_SUPERVISOR])
		_user(EXEC, [C.ROLE_EXECUTIVE])
		_user(ADMIN, [C.ROLE_ADMIN])
		_user(SUP_ADMIN, [C.ROLE_SUPERVISOR, C.ROLE_ADMIN])
		_grant(
			DA1,
			C.ROLE_DA,
			da_id="DA-000001",
			region_scope="ET04",
			zone_scope="ET04-Z01",
			woreda_scope="ET04-W01",
		)
		_grant(DA4, C.ROLE_DA, da_id="DA-000004", region_scope="ET03", woreda_scope="ET03-W02")
		set_da_registry_id(DA1, "DA-000001")
		set_username(DA1, "DA-000001")
		set_da_registry_id(DA4, "DA-000004")
		set_username(DA4, "DA-000004")
		_grant(SUP, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP_OTHER, C.ROLE_SUPERVISOR, region_scope="ET03", woreda_scope="ET03-W02")
		_grant(EXEC, C.ROLE_EXECUTIVE, region_scope="ET04")
		# The Administrator reaches the test Regions through Region grants only, never a Woreda:
		# they may decide, but supervise no Woreda, so they can never submit.
		for region in ("ET03", "ET04"):
			_grant(ADMIN, C.ROLE_ADMIN, region_scope=region)
		_grant(SUP_ADMIN, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		# Submit scope reads Woreda from DA Hierarchy (not registry get_da).
		ensure_root()
		self._ensure_hierarchy(
			DA1,
			full_name="Abebe Bekele",
			region="ET04",
			zone="ET04-Z01",
			woreda="ET04-W01",
			kebele="ET04-W01-K03",
		)
		self._ensure_hierarchy(
			DA4,
			full_name="Hana Girma",
			region="ET03",
			woreda="ET03-W02",
		)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.local.request = None

	def tearDown(self):
		frappe.set_user("Administrator")
		_clean()
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		MockDARegistryClient.reset()

	# -- helpers --------------------------------------------------------------------------

	def _submit_as(self, user, **kwargs):
		"""Submit a change request as ``user`` (the service commits it on success)."""
		frappe.set_user(user)
		return api.submit(**kwargs)

	def _set_status(self, user, name, status):
		"""Move PCR status the way Desk does: Workflow action when the site has one,
		otherwise a direct status save (CI sites without a PCR Workflow)."""
		from frappe.model.workflow import apply_workflow, get_transitions, get_workflow_name

		frappe.set_user(user)
		doc = frappe.get_doc(PCR, name)
		if get_workflow_name(PCR):
			action = {APPROVED: "Approve", REJECTED: "Reject", CANCELLED: "Cancel"}.get(status)
			self.assertIsNotNone(action, status)
			# Match Approvals: transition role is the right; write on the DocType is not required.
			doc.flags.ignore_permissions = True
			allowed = {(t.action or "") for t in get_transitions(doc)}
			self.assertIn(action, allowed, f"Workflow missing {action} from {doc.status}: {allowed}")
			doc = apply_workflow(doc, action)
		else:
			doc.status = status
			doc.save()
		return svc.serialize(doc)

	def _notified(self, user):
		return frappe.get_all("DA Notification", filters={"user": user}, pluck="title")

	def _error(self, out, status_code):
		self.assertEqual(out["status"], "error", out)
		self.assertEqual(frappe.response.get("http_status_code"), status_code, out)

	# -- view -----------------------------------------------------------------------------

	def test_a_supervisor_sees_a_da_of_their_woreda(self):
		frappe.set_user(SUP)
		d = api.agent_profile("DA-000001")["data"]
		self.assertEqual(d["profile"]["da_id"], "DA-000001")
		self.assertTrue(d["can_request"])

	def test_an_executive_reads_a_da_of_their_region_and_cannot_request(self):
		frappe.set_user(EXEC)
		out = api.agent_profile("DA-000001")
		self.assertEqual(out["status"], "success", out)
		self.assertFalse(out["data"]["can_request"])
		frappe.set_user(ADMIN)
		self.assertFalse(api.agent_profile("DA-000001")["data"]["can_request"])  # approves, never asks

	def test_coded_fields_carry_codes_and_the_profile_reads_no_master_data(self):
		frappe.set_user(SUP)
		with patch.object(MockDARegistryClient, "attribute_values") as master_data:
			d = api.agent_profile("DA-000001")["data"]
		master_data.assert_not_called()
		self.assertEqual(
			sorted(d["editable_fields"]),
			["email", "marital_status", "mobile", "specialisation", "telegram"],
		)
		self.assertIn("reports_to", d["locked_fields"])
		self.assertIn("woreda", d["locked_fields"])
		spec = d["fields"]["specialisation"]
		# the list is named, its options are read by the screen from Master Data
		self.assertEqual(spec["master_data_list"], "DA_SPECIALISATION")
		self.assertNotIn("options", spec)
		self.assertNotIn("current_label", spec)
		self.assertEqual(spec["current"], "CROP_PRODUCTION")
		self.assertEqual(
			(d["profile"]["specialisation"], d["profile"]["position"]),
			("CROP_PRODUCTION", "DEVELOPMENT_AGENT"),
		)
		# geo / reports_to stay on the read profile but are not PCR-editable catalog fields
		self.assertNotIn("woreda", d["fields"])
		self.assertEqual(d["profile"]["woreda"], "ET04-W01")
		self.assertNotIn("education_tier", d["fields"])
		self.assertEqual((d["profile"]["education_tier"], d["profile"]["passout_year"]), ("DIPLOMA", 2011))
		self.assertEqual(set(d["list_options"]), {"passout_year", "certificate", "photo"})
		self.assertEqual(d["fields"]["mobile"]["current"], "+251911000001")
		keys = {name: f["profile_key"] for name, f in d["fields"].items()}
		self.assertEqual(keys["telegram"], "telegram_number")
		self.assertEqual(keys["mobile"], "mobile")
		for name, key in keys.items():
			self.assertIn(key, d["profile"], name)

	def _ensure_hierarchy(
		self, user, *, full_name, region=None, zone=None, woreda=None, kebele=None, designation=None
	):
		frappe.set_user("Administrator")
		# Hierarchy full_name is fetch_from User; set the User display name first.
		frappe.db.set_value("User", user, "full_name", full_name)
		existing = frappe.db.get_value("DA Hierarchy", {"user": user}, "name")
		if existing:
			doc = frappe.get_doc("DA Hierarchy", existing)
			doc.region = region
			doc.zone = zone
			doc.woreda = woreda
			doc.kebele = kebele
			# Clear leftover designation from a prior test so save is not stuck on a deleted Position.
			doc.designation = designation
			doc.flags.ignore_links = True
			doc.save(ignore_permissions=True)
			frappe.db.set_value("DA Hierarchy", existing, "full_name", full_name)
			return
		doc = frappe.get_doc(
			{
				"doctype": "DA Hierarchy",
				"user": user,
				"region": region,
				"zone": zone,
				"woreda": woreda,
				"kebele": kebele,
				"designation": designation,
				"parent_da_hierarchy": ROOT,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value("DA Hierarchy", doc.name, "full_name", full_name)

	def _delete_node(self, user):
		frappe.set_user("Administrator")
		for name in frappe.get_all("DA Hierarchy", filters={"user": user}, pluck="name"):
			frappe.delete_doc("DA Hierarchy", name, ignore_permissions=True, force=True)

	def test_reports_to_comes_from_the_da_hierarchy_without_a_registry_call(self):
		MockDARegistryClient.shared()._records["DA-000001"]["reports_to"] = "DA-000004"
		frappe.set_user("Administrator")
		node = frappe.get_doc("DA Hierarchy", {"user": DA4})
		node.designation = "SUPERVISOR"
		node.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep
		frappe.set_user(SUP)
		with patch.object(
			MockDARegistryClient, "get_da", side_effect=MockDARegistryClient.get_da, autospec=True
		) as get_da:
			p = api.agent_profile("DA-000001")["data"]
		self.assertEqual([call.args[1] for call in get_da.call_args_list], ["DA-000001"])
		self.assertEqual(
			(
				p["profile"]["reports_to"],
				p["profile"]["reports_to_name"],
				p["profile"]["reports_to_position"],
			),
			("DA-000004", "Hana Girma", "SUPERVISOR"),
		)
		self.assertNotIn("reports_to", p["fields"])
		self.assertIn("reports_to", p["locked_fields"])

	# -- submit ---------------------------------------------------------------------------

	def test_submit_validation(self):
		# The Supervisor of the Woreda asks, so each request reaches the field checks (a caller
		# who does not supervise the Woreda would be refused before them).
		frappe.set_user(SUP)
		frappe.db.commit()  # nosemgrep: the error calls below roll back uncommitted rows
		cases = [
			{"section": "Contact", "action": "update", "changes": [_chg("salary", None, "1")]},
			{"section": "Contact", "action": "update", "changes": []},
			{"section": "Contact", "action": "update", "changes": [_chg("email", None, "not-an-email")]},
			{
				"section": "Contact",
				"action": "update",
				"changes": [_chg("alternate_mobile", None, "+251911000222")],
			},
			{"section": "Contact", "action": "update", "changes": [_chg("home_address", None, "House 12")]},
			{"section": "Contact", "action": "update", "changes": [_chg("mobile", None, "12345")]},
			{
				"section": "Contact",
				"action": "update",
				"changes": [
					_chg("mobile", None, "+251911999888"),
					_chg("specialisation", None, "Livestock"),
				],
			},
			{
				"section": "Identity",
				"action": "update",
				"changes": [_chg("fayda_id", None, "1234567890123456")],
				"reason": "Typo on the card",
			},
			{
				"section": "Identity",
				"action": "update",
				"changes": [_chg("first_name", None, "Abebe")],
				"reason": "Spelling on the Fayda card",
			},
			{"section": "Identity", "action": "update", "changes": [_chg("gender", None, "MALE")]},
			{"section": "Identity", "action": "update", "changes": [_chg("marital_status", None, "Unknown")]},
			{
				"section": "Qualifications",
				"action": "update",
				"changes": [_chg("position", None, "SENIOR_DA")],
			},
			{
				"section": "Qualifications",
				"action": "update",
				"changes": [_chg("reports_to", None, "DA-000004")],
			},
			{
				"section": "Location",
				"action": "update",
				"changes": [
					_chg("region", None, "ET04"),
					_chg("zone", None, "ET04-Z01"),
					_chg("woreda", None, "ET04-W01"),
					_chg("kebele", None, "ET04-W01-K05"),
				],
			},
			{"section": "Payroll", "action": "update", "changes": [_chg("mobile", None, "+251911999888")]},
			{"section": "Photo", "action": "add", "changes": [_chg("photo", None, {"document_id": "x"})]},
		]
		for body in cases:
			out = api.submit(user_id=DA1, **body)
			self._error(out, 400)
		self._error(api.submit(**{k: v for k, v in _contact().items() if k != "user_id"}), 400)
		self.assertEqual(frappe.db.count(PCR, {"da_id": ("in", TEST_DAS)}), 0)

	def test_submit_does_not_call_registry_get_da(self):
		frappe.set_user(SUP)
		with patch.object(MockDARegistryClient, "get_da") as get_da:
			out = api.submit(**_contact())
		self.assertEqual(out["status"], "success", out)
		get_da.assert_not_called()

	def test_submit_sets_da_hierarchy_from_user(self):
		"""PCR.da_hierarchy equals PCR.user (hierarchy doc name); da_position fetches designation."""
		self._ensure_hierarchy(
			DA1,
			full_name="Abebe Bekele",
			region="ET04",
			zone="ET04-Z01",
			woreda="ET04-W01",
			kebele="ET04-W01-K03",
			designation="SUPERVISOR",
		)
		frappe.db.commit()  # nosemgrep
		out = self._submit_as(SUP, **_contact())
		self.assertEqual(out["status"], "success", out)
		doc = frappe.get_doc(PCR, out["data"]["name"])
		self.assertEqual(doc.user, DA1)
		self.assertEqual(doc.da_hierarchy, DA1)
		self.assertEqual(doc.da_position, "SUPERVISOR")

	# -- auto-approval --------------------------------------------------------------------

	def _position_holder(self, user, *, flagged=1, active=1, da_id="DA-000001"):
		"""Give ``user`` a hierarchy node on a test DA Position and the DA-ID ``da_id``."""
		frappe.set_user("Administrator")
		frappe.reload_doc("DA Master", "doctype", "da_position", force=True)
		self.addCleanup(self._drop_position_holder, user, da_id)
		frappe.get_doc(
			{
				"doctype": "DA Position",
				"position_code": AUTO_POSITION,
				"position_name": "Auto Approve Test",
				"is_active": active,
				"auto_approve_profile_changes": flagged,
			}
		).insert(ignore_permissions=True)
		set_username(user, da_id)
		self._ensure_hierarchy(user, full_name=user.split("@")[0], region="ET04", designation=AUTO_POSITION)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _drop_position_holder(self, user, da_id):
		frappe.set_user("Administrator")
		_clean()
		for child in frappe.get_all("DA Hierarchy", filters={"parent_da_hierarchy": user}, pluck="name"):
			node = frappe.get_doc("DA Hierarchy", child)
			node.parent_da_hierarchy = ROOT
			node.save(ignore_permissions=True)
		self._delete_node(user)
		frappe.delete_doc("DA Position", AUTO_POSITION, ignore_permissions=True, force=True)
		set_username(user, None)
		set_username({"DA-000001": DA1, "DA-000004": DA4}[da_id], da_id)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _admin_only_workflow(self):
		"""A PCR Workflow where only an OAN Administrator approves, unless the site has one."""
		if get_workflow_name(PCR):
			return
		created = []
		for doctype, field, value in (
			("Workflow State", "workflow_state_name", PENDING),
			("Workflow State", "workflow_state_name", APPROVED),
			("Workflow Action Master", "workflow_action_name", "Approve"),
		):
			if not frappe.db.exists(doctype, value):
				frappe.get_doc({"doctype": doctype, field: value}).insert(ignore_permissions=True)
				created.append((doctype, value))

		def drop():
			frappe.set_user("Administrator")
			frappe.delete_doc("Workflow", AUTO_WORKFLOW, ignore_permissions=True, force=True)
			for doctype, name in created:
				frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
			frappe.clear_cache(doctype=PCR)
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

		self.addCleanup(drop)
		frappe.get_doc(
			{
				"doctype": "Workflow",
				"workflow_name": AUTO_WORKFLOW,
				"document_type": PCR,
				"workflow_state_field": "status",
				"is_active": 1,
				"send_email_alert": 0,
				"states": [
					{"state": PENDING, "doc_status": "0", "allow_edit": C.ROLE_ADMIN},
					{"state": APPROVED, "doc_status": "0", "allow_edit": C.ROLE_ADMIN},
				],
				"transitions": [
					{
						"state": PENDING,
						"action": "Approve",
						"next_state": APPROVED,
						"allowed": C.ROLE_ADMIN,
						"allow_self_approval": 0,
					}
				],
			}
		).insert(ignore_permissions=True)
		frappe.clear_cache(doctype=PCR)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def test_a_flagged_position_auto_approves_its_own_profile_change(self):
		self._position_holder(EXEC)
		self._admin_only_workflow()
		out = self._submit_as(EXEC, **_contact(user_id=EXEC))
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["status"], APPROVED)
		doc = frappe.get_doc(PCR, out["data"]["name"])
		self.assertEqual((doc.status, doc.registry_sync_state), (APPROVED, "Accepted"))
		self.assertEqual(len(MockDARegistryClient.shared().pushed), 1)
		self.assertFalse(
			frappe.db.exists("DA Notification", {"reference_doctype": PCR, "reference_name": doc.name})
		)
		self.assertFalse(
			frappe.db.exists(
				"Workflow Action", {"reference_doctype": PCR, "reference_name": doc.name, "status": "Open"}
			)
		)
		# Outside auto-approval the Workflow still guards the transition.
		frappe.db.set_value("DA Position", AUTO_POSITION, "auto_approve_profile_changes", 0)
		pending = self._submit_as(EXEC, **_contact(user_id=EXEC))["data"]["name"]
		other = frappe.get_doc(PCR, pending)
		other.status = APPROVED
		with patch.object(svc, "sync_approved_change"), self.assertRaises(WorkflowPermissionError):
			other.save()
		frappe.db.rollback()

	def test_an_unflagged_or_inactive_position_stays_pending(self):
		self._position_holder(ADMIN, flagged=0)
		out = self._submit_as(ADMIN, **_contact(user_id=ADMIN))
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["status"], PENDING)
		frappe.db.set_value("DA Position", AUTO_POSITION, {"auto_approve_profile_changes": 1, "is_active": 0})
		out = self._submit_as(ADMIN, **_contact(user_id=ADMIN))
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["status"], PENDING)
		self.assertEqual(MockDARegistryClient.shared().pushed, [])

	def test_a_flagged_user_changing_another_profile_stays_pending(self):
		self._position_holder(EXEC, da_id="DA-000004")
		holder = frappe.get_doc("DA Hierarchy", EXEC)
		holder.is_group = 1
		holder.save(ignore_permissions=True)
		child = frappe.get_doc("DA Hierarchy", DA1)
		child.parent_da_hierarchy = EXEC
		child.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		out = self._submit_as(EXEC, **_contact(user_id=DA1))
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["status"], PENDING)
		self.assertEqual(MockDARegistryClient.shared().pushed, [])

	def test_a_failed_auto_approval_sync_leaves_no_request(self):
		_user(COMMS, [C.ROLE_COMMS])
		self._position_holder(COMMS)
		refuse = IntegrationResult(accepted=False, message="refused", error_code="REQ-VAL-001")
		with patch.object(MockDARegistryClient, "push_profile_update", return_value=refuse):
			out = self._submit_as(COMMS, **_contact(user_id=COMMS))
		self._error(out, 400)
		self.assertIn("The change was not saved.", out["message"])
		self.assertFalse(frappe.db.exists(PCR, {"user": COMMS}))

	# -- Desk Workflow decide (HTTP decide/cancel removed) --------------------------------

	def test_a_supervisor_requests_and_an_administrator_approves(self):
		out = self._submit_as(
			SUP,
			section="Qualifications",
			action="update",
			changes=[_chg("specialisation", "CROP_PRODUCTION", "LIVESTOCK")],
			reason="Reassigned specialisation",
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		r = out["data"]
		self.assertEqual(r["status"], PENDING)
		self.assertEqual(r["da_id"], "DA-000001")
		g = _group0(r)
		self.assertEqual((g["section"], g["action"]), ("Qualifications", "update"))
		self.assertEqual(_prop0(r)["property"], "specialisation")
		self.assertEqual(_prop0(r)["new"], "LIVESTOCK")
		self.assertTrue(any("requested" in t.lower() for t in self._notified(DA1)))
		# Approve syncs to the registry before Approved is saved (mock accepts the push).
		d = self._set_status(ADMIN, r["name"], APPROVED)
		self.assertEqual(d["status"], APPROVED)
		self.assertEqual(d["registry_sync_state"], "Accepted")
		self.assertTrue((d.get("registry_reference") or "").strip())
		self.assertEqual(len(MockDARegistryClient.shared().pushed), 1)
		self.assertEqual(MockDARegistryClient.shared().section_changes, [])

	def test_approve_is_blocked_when_registry_refuses(self):
		from da_services.integrations.da_registry.schemas import IntegrationResult

		out = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911999888")],
			user_id=DA1,
		)
		name = out["data"]["name"]
		refuse = IntegrationResult(accepted=False, message="refused", error_code="REQ-VAL-001")
		with patch.object(MockDARegistryClient, "push_profile_update", return_value=refuse):
			frappe.set_user(ADMIN)
			doc = frappe.get_doc("DA Profile Change Request", name)
			with self.assertRaises(frappe.ValidationError) as ctx:
				svc.sync_approved_change(doc)
			self.assertEqual(
				str(ctx.exception),
				"The DA Registry did not accept this change: refused. The request is still pending.",
			)
		row = frappe.get_doc("DA Profile Change Request", name)
		self.assertEqual(row.status, PENDING)

	def test_approve_blocked_message_says_why(self):
		from da_services.integrations.da_registry.client import (
			DARegistryAuthError,
			DARegistryError,
			DARegistryNotConfigured,
			DARegistryUnavailable,
		)

		doc = frappe._dict(name="DA-PCR-TEST")
		cases = [
			(DARegistryUnavailable("timeout"), None, "could not be reached"),
			(DARegistryAuthError("expired"), None, "sign in again"),
			(DARegistryNotConfigured(["DA Registry Domain"]), None, "not set up"),
			(
				DARegistryError("Mobile already in use", code="REQ-VAL-001"),
				"REQ-VAL-001",
				"did not accept this change: Mobile already in use.",
			),
			(None, "REQ-VAL-001", "no reason was given"),
			(
				frappe.ValidationError("Change request has no section changes."),
				None,
				"could not be approved: Change request has no section changes.",
			),
			(KeyError("x"), None, "reference DA-PCR-TEST"),
		]
		for exc, code, expected in cases:
			reason = "" if exc is None else str(exc)
			with self.subTest(exc=exc):
				self.assertIn(expected, svc._approve_blocked_message(doc, exc, code, reason))

	def test_approve_passes_the_caller_credentials_to_the_registry_sync(self):
		"""before_save hands doc.flags.caller_credentials (set by POST /approvals/action) on."""
		name = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911333000")],
			user_id=DA1,
		)["data"]["name"]
		frappe.set_user(ADMIN)
		doc = frappe.get_doc(PCR, name)
		doc._doc_before_save = frappe.get_doc(PCR, name)
		doc.status = APPROVED
		doc.flags.caller_credentials = ("tok", "csrf")
		with patch.object(svc, "sync_approved_change") as sync:
			doc.before_save()
		sync.assert_called_once_with(doc, credentials=("tok", "csrf"))

	def test_bulk_approve_reports_mixed_when_one_push_fails(self):
		"""One PCR syncs, one refuses: bulk reports succeeded/failed via summary (no partial)."""
		from frappe.model.workflow import get_workflow_name

		from da_services.integrations.da_registry.schemas import IntegrationResult
		from da_services.services import workflow_actions as wf

		if not get_workflow_name(PCR):
			return

		ok = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911111000")],
			user_id=DA1,
		)["data"]["name"]
		bad = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("telegram", None, "+251911222000")],
			user_id=DA1,
		)["data"]["name"]
		refuse = IntegrationResult(accepted=False, message="refused", error_code="REQ-VAL-001")
		real_push = MockDARegistryClient.push_profile_update

		def push(self, update):
			if update.reference == bad:
				return refuse
			return real_push(self, update)

		frappe.set_user(ADMIN)
		with patch.object(MockDARegistryClient, "push_profile_update", push):
			out = wf.apply_bulk_action(
				[
					{"reference_doctype": PCR, "reference_name": ok},
					{"reference_doctype": PCR, "reference_name": bad},
				],
				"approve",
			)
		self.assertNotIn("partial", out)
		self.assertEqual(out["summary"]["succeeded"], 1, out)
		self.assertEqual(out["summary"]["failed"], 1, out)
		self.assertEqual(out["failed"][0]["reference_name"], bad)
		ok_doc = frappe.get_doc(PCR, ok)
		self.assertEqual(ok_doc.status, APPROVED)
		self.assertEqual(ok_doc.registry_sync_state, "Accepted")
		self.assertTrue((ok_doc.registry_reference or "").strip())
		self.assertFalse((ok_doc.registry_reference or "").startswith("ALREADY-"))
		bad_doc = frappe.get_doc(PCR, bad)
		self.assertEqual(bad_doc.status, PENDING)
		self.assertNotEqual(bad_doc.registry_sync_state, "Accepted")

	def test_approve_certificate_push_includes_title(self):
		frappe.set_user(SUP)
		up = api.upload_document(filename="title-cert.png", content=_PNG)
		self.assertEqual(up["status"], "success", up)
		doc_id = up["data"]["document_id"]
		cert = self._submit_as(
			SUP,
			section="Certificates",
			action="add",
			changes=[
				_chg(
					"certificates:qual-000001-1",
					None,
					{
						"record_id": "qual-000001-1",
						"title": "Certificate of training",
						"issuer": "MoA",
						"document_id": doc_id,
						"file_name": "title-cert.png",
						"url": up["data"]["url"],
					},
				)
			],
			reason="Title on push",
			user_id=DA1,
		)
		self.assertEqual(cert["status"], "success", cert)
		d = self._set_status(ADMIN, cert["data"]["name"], APPROVED)
		self.assertEqual(d["status"], APPROVED)
		self.assertEqual(d["registry_sync_state"], "Accepted")
		pushed = MockDARegistryClient.shared().section_changes
		self.assertTrue(pushed, "expected a section push for Certificates")
		certs = (pushed[-1].rows[0] or {}).get("certificates") or []
		match = next((c for c in certs if c.get("document_id") == doc_id), None)
		self.assertIsNotNone(match, certs)
		self.assertEqual(match.get("title"), "Certificate of training")

	def test_the_owner_cancels_a_request_waiting_for_a_decision(self):
		name = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911222333")],
			user_id=DA1,
		)["data"]["name"]
		d = self._set_status(SUP, name, CANCELLED)
		self.assertEqual(d["status"], CANCELLED)

	def test_an_administrator_rejects_a_request(self):
		name = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("telegram", None, "+251911222333")],
			reason="New line",
			user_id=DA1,
		)["data"]["name"]
		d = self._set_status(ADMIN, name, REJECTED)
		self.assertEqual(d["status"], REJECTED)

	def test_a_second_open_request_for_the_same_field_succeeds(self):
		first = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911222333")],
			user_id=DA1,
		)
		self.assertEqual(first["status"], "success", first)
		second = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911222444")],
			user_id=DA1,
		)
		self.assertEqual(second["status"], "success", second)
		self.assertNotEqual(first["data"]["name"], second["data"]["name"])

	def test_multi_section_submit_groups_changes(self):
		out = self._submit_as(
			SUP,
			changes=[
				{
					"section": "Contact",
					"action": "update",
					"changes": [_chg("mobile", "+251911000001", "+251911888777")],
				},
				{
					"section": "Qualifications",
					"action": "update",
					"changes": [_chg("specialisation", "CROP_PRODUCTION", "LIVESTOCK")],
				},
			],
			reason="Two sections",
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		r = out["data"]
		self.assertEqual(len(r["changes"]), 2)
		self.assertEqual(
			[(g["section"], g["action"]) for g in r["changes"]],
			[("Contact", "update"), ("Qualifications", "update")],
		)
		self.assertEqual(r["changes"][0]["changes"][0]["property"], "mobile")
		self.assertEqual(r["changes"][1]["changes"][0]["property"], "specialisation")
		doc = frappe.get_doc(PCR, r["name"])
		rows = {(it.section, it.action, it.property) for it in doc.change_items}
		self.assertEqual(
			rows,
			{("Contact", "update", "mobile"), ("Qualifications", "update", "specialisation")},
		)

	def test_approve_multi_section_cert_and_photo_use_distinct_document_ids(self):
		"""Certificates + Photo in one PCR must push each section's own document_id."""
		frappe.set_user(SUP)
		cert_up = api.upload_document(filename="multi-cert.png", content=_PNG)
		photo_up = api.upload_document(filename="multi-photo.png", content=_PNG)
		cert_id = cert_up["data"]["document_id"]
		photo_id = photo_up["data"]["document_id"]
		self.assertNotEqual(cert_id, photo_id)
		# Seed parent uploaded_document_id with the certificate (legacy single-file field)
		# so Approve must still prefer Photo's to.document_id for the photo push.
		out = self._submit_as(
			SUP,
			changes=[
				{
					"section": "Certificates",
					"action": "add",
					"changes": [
						_chg(
							"certificates:qual-000001-1",
							None,
							{
								"record_id": "qual-000001-1",
								"title": "Multi cert",
								"document_id": cert_id,
								"file_name": "multi-cert.png",
							},
						)
					],
				},
				{
					"section": "Photo",
					"action": "set",
					"changes": [
						_chg(
							"photo",
							None,
							{"document_id": photo_id, "file_name": "multi-photo.png"},
						)
					],
				},
			],
			reason="Cert + photo distinct ids",
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		name = out["data"]["name"]
		frappe.db.set_value(PCR, name, "uploaded_document_id", cert_id, update_modified=False)
		d = self._set_status(ADMIN, name, APPROVED)
		self.assertEqual(d["status"], APPROVED)
		self.assertEqual(d["registry_sync_state"], "Accepted")
		section_pushes = MockDARegistryClient.shared().section_changes
		# Last two pushes for this PCR: Certificates then Photo (group order).
		ours = [c for c in section_pushes if c.reference == name]
		self.assertGreaterEqual(len(ours), 2, ours)
		cert_push = next(c for c in ours if c.section_register_id is not None)
		photo_push = next(c for c in ours if c.section_register_id is None)
		certs = (cert_push.rows[0] or {}).get("certificates") or []
		self.assertTrue(any(c.get("document_id") == cert_id for c in certs), certs)
		self.assertEqual(photo_push.rows[0].get("record_image_document_id"), photo_id)
		ref = MockDARegistryClient.shared().get_da("DA-000001")
		self.assertEqual(ref.photo_document_id, photo_id)

	def test_approve_multi_section_pushes_each_section(self):
		from da_services.integrations.da_registry.schemas import IntegrationResult

		out = self._submit_as(
			SUP,
			changes=[
				{
					"section": "Contact",
					"action": "update",
					"changes": [_chg("mobile", "+251911000001", "+251911777666")],
				},
				{
					"section": "Qualifications",
					"action": "update",
					"changes": [_chg("specialisation", "CROP_PRODUCTION", "LIVESTOCK")],
				},
			],
			reason="Approve both",
			user_id=DA1,
		)
		name = out["data"]["name"]
		d = self._set_status(ADMIN, name, APPROVED)
		self.assertEqual(d["status"], APPROVED)
		self.assertEqual(d["registry_sync_state"], "Accepted")
		self.assertEqual(len(MockDARegistryClient.shared().pushed), 2)
		refs = [r.strip() for r in (d.get("registry_reference") or "").split(",") if r.strip()]
		self.assertEqual(len(refs), 2)

		# Second PCR: first section push ok, second refuses → Approve blocked.
		blocked = self._submit_as(
			SUP,
			changes=[
				{
					"section": "Contact",
					"action": "update",
					"changes": [_chg("telegram", None, "+251911111222")],
				},
				{
					"section": "Identity",
					"action": "update",
					"changes": [_chg("marital_status", "MARRIED", "SINGLE")],
				},
			],
			user_id=DA1,
		)["data"]["name"]
		refuse = IntegrationResult(accepted=False, message="refused", error_code="REQ-VAL-001")
		calls = {"n": 0}
		real_push = MockDARegistryClient.push_profile_update

		def push(self, update):
			calls["n"] += 1
			if calls["n"] >= 2:
				return refuse
			return real_push(self, update)

		frappe.set_user(ADMIN)
		doc = frappe.get_doc(PCR, blocked)
		with patch.object(MockDARegistryClient, "push_profile_update", push):
			with self.assertRaises(frappe.ValidationError) as ctx:
				svc.sync_approved_change(doc)
			self.assertEqual(
				str(ctx.exception),
				"The DA Registry did not accept this change: refused. The request is still pending.",
			)
		row = frappe.get_doc(PCR, blocked)
		self.assertEqual(row.status, PENDING)
		self.assertNotEqual(row.registry_sync_state, "Accepted")

	# -- list / file sections -------------------------------------------------------------

	def test_education_and_family_submit_via_section(self):
		out = self._submit_as(
			SUP,
			section="Education records",
			action="add",
			changes=[_chg("record:new", None, {"education_level": "DEGREE", "passout_year": 2015})],
			reason="Added degree",
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		r = out["data"]
		self.assertEqual((_group0(r)["section"], _group0(r)["action"]), ("Education records", "add"))
		self.assertEqual(_prop0(r)["property"], "record:new")
		self.assertEqual(r["status"], PENDING)

		fam = self._submit_as(
			SUP,
			section="Family members",
			action="add",
			changes=[_chg("family:new", None, {"name": "Yonas Abebe", "relationship": "REL_SON"})],
			reason="New dependent",
			user_id=DA1,
			client_op_id="fam-add-1",
		)
		self.assertEqual(fam["status"], "success", fam)
		self.assertEqual(_group0(fam["data"])["section"], "Family members")
		self.assertEqual(_prop0(fam["data"])["property"], "family:new")
		# Same client_op_id returns the same row
		again = self._submit_as(
			SUP,
			section="Family members",
			action="add",
			changes=[_chg("family:new", None, {"name": "Yonas Abebe", "relationship": "REL_SON"})],
			user_id=DA1,
			client_op_id="fam-add-1",
		)
		self.assertEqual(again["data"]["name"], fam["data"]["name"])

	def test_family_update_uses_record_id_in_old_new(self):
		member_id = "mem-000001"
		out = self._submit_as(
			SUP,
			section="Family members",
			action="update",
			changes=[
				_chg(
					"family",
					{
						"record_id": member_id,
						"name": "Yonas Abebe",
						"relationship": "REL_SON",
						"date_of_birth": "2010-05-01",
					},
					{
						"record_id": member_id,
						"name": "Yonas Abebe",
						"relationship": "REL_DAUGHTER",
						"date_of_birth": "2010-05-01",
					},
				)
			],
			reason="Corrected relationship",
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		change = _prop0(out["data"])
		self.assertEqual(change["property"], "family")
		self.assertEqual(change["new"]["record_id"], member_id)

		legacy = self._submit_as(
			SUP,
			section="Family members",
			action="update",
			changes=[_chg(f"family:{member_id}", None, {"name": "X", "relationship": "REL_SON"})],
			user_id=DA1,
		)
		self._error(legacy, 400)

		missing = self._submit_as(
			SUP,
			section="Family members",
			action="update",
			changes=[_chg("family", {"name": "X"}, {"name": "Y", "relationship": "REL_SON"})],
			user_id=DA1,
		)
		self._error(missing, 400)

	def test_family_second_open_request_for_same_member_succeeds(self):
		first = self._submit_as(
			SUP,
			section="Family members",
			action="update",
			changes=[
				_chg(
					"family",
					{"record_id": "mem-a", "name": "A", "relationship": "REL_SON"},
					{"record_id": "mem-a", "name": "A2", "relationship": "REL_SON"},
				)
			],
			user_id=DA1,
		)
		self.assertEqual(first["status"], "success", first)
		other = self._submit_as(
			SUP,
			section="Family members",
			action="update",
			changes=[
				_chg(
					"family",
					{"record_id": "mem-b", "name": "B", "relationship": "REL_DAUGHTER"},
					{"record_id": "mem-b", "name": "B2", "relationship": "REL_DAUGHTER"},
				)
			],
			user_id=DA1,
		)
		self.assertEqual(other["status"], "success", other)
		again = self._submit_as(
			SUP,
			section="Family members",
			action="update",
			changes=[
				_chg(
					"family",
					{"record_id": "mem-a", "name": "A", "relationship": "REL_SON"},
					{"record_id": "mem-a", "name": "A3", "relationship": "REL_SON"},
				)
			],
			user_id=DA1,
		)
		self.assertEqual(again["status"], "success", again)
		self.assertNotEqual(first["data"]["name"], again["data"]["name"])

	def test_family_delete_uses_record_id_in_old(self):
		member_id = "mem-del-001"
		out = self._submit_as(
			SUP,
			section="Family members",
			action="delete",
			changes=[
				_chg(
					"family",
					{"record_id": member_id, "name": "Yonas Abebe", "relationship": "REL_SON"},
					None,
				)
			],
			reason="Moved out",
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		change = _prop0(out["data"])
		self.assertEqual(change["property"], "family")
		self.assertEqual(change["old"]["record_id"], member_id)
		self.assertIsNone(change["new"])

	def test_list_section_second_open_request_succeeds(self):
		first = self._submit_as(
			SUP,
			section="Education records",
			action="update",
			changes=[
				_chg(
					"record:qual-000001-2",
					{"education_level": "DIPLOMA", "passout_year": 2011},
					{"education_level": "DIPLOMA", "passout_year": 2012},
				)
			],
			user_id=DA1,
		)
		self.assertEqual(first["status"], "success", first)
		out = self._submit_as(
			SUP,
			section="Education records",
			action="update",
			changes=[
				_chg(
					"record:qual-000001-2",
					{"education_level": "DIPLOMA", "passout_year": 2011},
					{"education_level": "DIPLOMA", "passout_year": 2013},
				)
			],
			user_id=DA1,
		)
		self.assertEqual(out["status"], "success", out)
		self.assertNotEqual(first["data"]["name"], out["data"]["name"])

	def test_upload_then_certificate_and_photo(self):
		frappe.set_user(SUP)
		up = api.upload_document(filename="diploma.png", content=_PNG)
		self.assertEqual(up["status"], "success", up)
		doc_id = up["data"]["document_id"]
		self.assertTrue(doc_id)
		self.assertTrue(up["data"].get("url"))
		self.assertEqual(MockDARegistryClient.shared().documents[-1][0], "diploma.png")

		cert = self._submit_as(
			SUP,
			section="Certificates",
			action="add",
			changes=[
				_chg(
					"certificates:qual-000001-1",
					None,
					{
						"record_id": "qual-000001-1",
						"title": "Certificate of training",
						"issuer": "MoA",
						"document_id": doc_id,
						"file_name": "diploma.png",
						"url": up["data"]["url"],
					},
				)
			],
			reason="Training certificate",
			user_id=DA1,
		)
		self.assertEqual(cert["status"], "success", cert)
		self.assertEqual(_group0(cert["data"])["section"], "Certificates")
		self.assertEqual(_group0(cert["data"])["action"], "add")
		self.assertEqual(_prop0(cert["data"])["new"]["document_id"], doc_id)
		self.assertTrue(
			frappe.db.exists(
				"DA Certificate",
				{"change_request": cert["data"]["name"], "da_id": "DA-000001"},
			)
		)
		doc = frappe.get_doc(PCR, cert["data"]["name"])
		self.assertFalse(doc.staging_file_url)  # no Garage staging on the new path

		photo_up = api.upload_document(filename="portrait.png", content=_PNG)
		photo = self._submit_as(
			SUP,
			section="Photo",
			action="set",
			changes=[
				_chg(
					"photo",
					None,
					{
						"document_id": photo_up["data"]["document_id"],
						"file_name": "portrait.png",
						"url": photo_up["data"]["url"],
					},
				)
			],
			user_id=DA1,
		)
		self.assertEqual(photo["status"], "success", photo)
		self.assertEqual(_group0(photo["data"])["section"], "Photo")
		self.assertEqual(_group0(photo["data"])["action"], "set")
		self.assertEqual(_prop0(photo["data"])["property"], "photo")

		rm_cert = self._submit_as(
			SUP,
			section="Certificates",
			action="delete",
			changes=[
				_chg(
					"certificates:qual-000001-2",
					{"document_id": "doc-cert-000001-a"},
					None,
				)
			],
			user_id=DA1,
		)
		self.assertEqual(rm_cert["status"], "success", rm_cert)
		self._set_status(SUP, photo["data"]["name"], CANCELLED)
		rm_photo = self._submit_as(
			SUP,
			section="Photo",
			action="delete",
			changes=[_chg("photo", {"document_id": "doc-photo-old"}, None)],
			user_id=DA1,
		)
		self.assertEqual(rm_photo["status"], "success", rm_photo)
		self.assertEqual(_prop0(rm_photo["data"])["property"], "photo")

	# -- list / mine ----------------------------------------------------------------------

	def test_change_requests_list_and_mine(self):
		name = self._submit_as(
			SUP,
			section="Contact",
			action="update",
			changes=[_chg("mobile", "+251911000001", "+251911222333")],
			user_id=DA1,
		)["data"]["name"]
		with as_user(SUP):
			rows, _total = svc.list_change_requests(user_id=DA1)
			self.assertEqual([r["name"] for r in rows], [name])
			mine, _total = svc.list_change_requests(user_id=DA1, mine=True)
			self.assertEqual([r["name"] for r in mine], [name])  # the submitter's own
		with as_user(ADMIN):
			rows, _total = svc.list_change_requests(user_id=DA1)
			self.assertIn(name, [r["name"] for r in rows])  # the Administrator sees it
			mine, _total = svc.list_change_requests(user_id=DA1, mine=True)
			self.assertEqual(mine, [])  # but it is not theirs

	def test_ethiopian_year(self):
		cases = {
			date(2026, 9, 10): 2018,
			date(2026, 9, 11): 2019,  # Enkutatash
			date(2026, 11, 12): 2019,
			date(2027, 1, 1): 2019,
			date(2023, 9, 11): 2015,  # 2024 is a leap year: the new year falls on 12 September
			date(2023, 9, 12): 2016,
		}
		for day, year in cases.items():
			self.assertEqual(profile_fields.ethiopian_year(day), year, day)
