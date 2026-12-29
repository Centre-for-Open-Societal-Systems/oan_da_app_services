"""Broadcast notifications: Communications Officer -> DAs in a scope (T2)."""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import today
from PIL import Image

from da_services.api.v1 import agents as agents_api
from da_services.api.v1 import broadcasts as broadcasts_api
from da_services.api.v1 import notifications as api
from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ensure_root
from da_services.services import broadcast_delivery as delivery
from da_services.services import constants as C
from da_services.services import geo, storage
from da_services.services import notifications as svc
from da_services.services.notifications import BroadcastEvidenceFile
from da_services.tests.fixtures import as_user, ensure_geo_masters, insert_kebele_assignment


def _png(color: str = "green") -> bytes:
	buf = BytesIO()
	Image.new("RGB", (2, 2), color).save(buf, "PNG")
	return buf.getvalue()


class _FakeS3Client:
	def __init__(self):
		self.objects = {}

	def put_object(self, Bucket, Key, Body, ContentType):
		self.objects[(Bucket, Key)] = (Body, ContentType)

	def get_object(self, Bucket, Key):
		body, _ = self.objects[(Bucket, Key)]
		return {"Body": BytesIO(body)}

	def delete_object(self, Bucket, Key):
		self.objects.pop((Bucket, Key), None)

	def generate_presigned_url(self, ClientMethod, Params=None, ExpiresIn=300):
		params = Params or {}
		return f"https://garage.test/{params.get('Bucket')}/{params.get('Key')}?exp={ExpiresIn}"


def _garage_patches(fake_client=None):
	fake_client = fake_client or _FakeS3Client()
	fake_settings = SimpleNamespace(
		use_external_storage=1,
		s3_bucket="da-docs",
		s3_key_prefix="da-services",
		s3_endpoint="http://garage:3900",
		s3_region="us-east-1",
		s3_access_key="key",
		get_password=lambda *_a, **_k: "secret",
		da_evidence_max_mb=10,
	)
	return (
		patch.object(storage, "_get_settings", return_value=fake_settings),
		patch.object(storage, "_s3_client", return_value=fake_client),
		patch("da_services.services.visits._evidence_max_bytes", return_value=10 * 1024 * 1024),
	)


DA_W01 = "bc-da-w01@da.local"  # ET04 / ET04-W01
DA_W02 = "bc-da-w02@da.local"  # ET04 / ET04-W02
DA_ET03 = "bc-da-et03@da.local"  # ET03 / ET03-W01
COMMS_NATIONAL = "bc-comms@da.local"  # no scope on grant
COMMS_W01 = "bc-comms-w01@da.local"  # woreda ET04-W01 only
SUP = "bc-sup@da.local"  # Supervisor of ET04-W01 (respective for DA_W01)
SUP_OTHER = "bc-sup-other@da.local"  # Supervisor of ET04-W02 (not respective for DA_W01)
ADMIN = "bc-admin@da.local"  # OAN Administrator
EXEC = "bc-exec@da.local"  # no scope on grant
KEBELE_W01 = "BC-K01"  # in ET04-W01; DA_W01 is posted here
KEBELE_W02 = "BC-K02"  # in ET04-W02; DA_W02 is posted here

ALL_USERS = (DA_W01, DA_W02, DA_ET03, COMMS_NATIONAL, COMMS_W01, SUP, SUP_OTHER, ADMIN, EXEC)
# A broadcast goes to the Development Agents of the DA Hierarchy (the My Team list): each DA has a node.
DA_POS, BOSS_POS = "ZZTEST-BC-DA", "ZZTEST-BC-BOSS"
MOBILE_W01 = "+251911000101"
NODES = {
	DA_W01: {
		"region": "ET04",
		"zone": "ET04-Z01",
		"woreda": "ET04-W01",
		"kebele": KEBELE_W01,
		"mobile_number": MOBILE_W01,
	},
	# No mobile number: an SMS broadcast has nothing to send this agent.
	DA_W02: {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W02", "kebele": KEBELE_W02},
	DA_ET03: {"region": "ET03", "zone": "ET03-Z01", "woreda": "ET03-W01"},
}


def _drop_nodes():
	for user in NODES:
		if frappe.db.exists("DA Hierarchy", user):
			frappe.delete_doc("DA Hierarchy", user, ignore_permissions=True, force=True)
	frappe.db.delete("DA Position", {"name": ("in", (DA_POS, BOSS_POS))})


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


def _kebele(code, woreda):
	if not frappe.db.exists("DA Kebele", code):
		doc = frappe.get_doc(
			{"doctype": "DA Kebele", "kebele_code": code, "kebele_name": f"Kebele {code}", "woreda": woreda}
		)
		doc.flags.ignore_validate = True
		doc.insert(ignore_permissions=True, ignore_links=True)


def _post(user, da_id, kebele, woreda, state="Effective"):
	insert_kebele_assignment(
		{
			"user": user,
			"da_id": da_id,
			"kebele": kebele,
			"state": state,
			"mode": "Manual",
			"effective_date": today(),
			"woreda": woreda,
		},
		ignore_permissions=True,
		ignore_links=True,
	)


SENDERS = (COMMS_NATIONAL, COMMS_W01, SUP, EXEC, "Administrator", DA_W01, DA_W02, DA_ET03)


class TestBroadcast(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		# The jobs commit their own transaction; here that is the test's. Tests run them by hand.
		for target, name in ((frappe, "enqueue"), (frappe.db, "commit")):
			patcher = patch.object(target, name)
			setattr(self, name, patcher.start())
			self.addCleanup(patcher.stop)
		frappe.db.delete("DA Notification", {"user": ("in", ALL_USERS)})
		parents = frappe.get_all("DA Broadcast", filters={"owner": ("in", SENDERS)}, pluck="name")
		if parents:
			frappe.db.delete("DA Broadcast Attachment", {"parent": ("in", parents)})
		frappe.db.delete("DA Broadcast", {"owner": ("in", SENDERS)})
		frappe.db.delete("DA RBAC Assignment", {"user": ("in", ALL_USERS)})
		# A grant becomes a User Permission only when its Region / Woreda is in the geo
		# master, and test_geo_master_sync empties those tables.
		ensure_geo_masters()
		_user(DA_W01, [C.ROLE_DA])
		_user(DA_W02, [C.ROLE_DA])
		_user(DA_ET03, [C.ROLE_DA])
		_user(COMMS_NATIONAL, [C.ROLE_COMMS])
		_user(COMMS_W01, [C.ROLE_COMMS])
		_user(SUP, [C.ROLE_SUPERVISOR])
		_user(SUP_OTHER, [C.ROLE_SUPERVISOR])
		_user(ADMIN, [C.ROLE_ADMIN])
		_user(EXEC, [C.ROLE_EXECUTIVE])
		_grant(DA_W01, C.ROLE_DA, da_id="DA-BC0001", region_scope="ET04", woreda_scope="ET04-W01")
		_grant(DA_W02, C.ROLE_DA, da_id="DA-BC0002", region_scope="ET04", woreda_scope="ET04-W02")
		_grant(DA_ET03, C.ROLE_DA, da_id="DA-BC0003", region_scope="ET03", woreda_scope="ET03-W01")
		_grant(COMMS_NATIONAL, C.ROLE_COMMS)
		_grant(COMMS_W01, C.ROLE_COMMS, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(SUP_OTHER, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W02")
		_grant(ADMIN, C.ROLE_ADMIN)
		frappe.db.delete("DA Kebele Assignment", {"kebele": ("in", (KEBELE_W01, KEBELE_W02))})
		_kebele(KEBELE_W01, "ET04-W01")
		_kebele(KEBELE_W02, "ET04-W02")
		_post(DA_W01, "DA-BC0001", KEBELE_W01, "ET04-W01")
		_post(DA_W02, "DA-BC0002", KEBELE_W02, "ET04-W02")
		# DA_ET03 has no Kebele assignment.
		ensure_root()
		_drop_nodes()
		for code, is_da in ((DA_POS, 1), (BOSS_POS, 0)):
			frappe.get_doc(
				{
					"doctype": "DA Position",
					"position_code": code,
					"position_name": code,
					"is_development_agent": is_da,
				}
			).insert(ignore_permissions=True)
		for user, area in NODES.items():
			frappe.get_doc({"doctype": "DA Hierarchy", "user": user, "designation": DA_POS, **area}).insert(
				ignore_permissions=True
			)

	def tearDown(self):
		frappe.set_user("Administrator")
		_drop_nodes()
		frappe.db.delete("DA Notification", {"user": ("in", ALL_USERS)})
		parents = frappe.get_all("DA Broadcast", filters={"owner": ("in", SENDERS)}, pluck="name")
		if parents:
			frappe.db.delete("DA Broadcast Attachment", {"parent": ("in", parents)})
		frappe.db.delete("DA Broadcast", {"owner": ("in", SENDERS)})
		frappe.db.delete("DA RBAC Assignment", {"user": ("in", ALL_USERS)})
		frappe.db.delete("DA Kebele Assignment", {"kebele": ("in", (KEBELE_W01, KEBELE_W02))})

	def _send(self, **kw):
		"""Create a privileged (or already-Approved) broadcast and run its background jobs."""
		out = svc.broadcast(**kw)
		self._run_jobs(out["broadcast_id"])
		return out

	def _run_jobs(self, name):
		delivery.build_recipient_logs(name)
		delivery.queue_broadcast_sms(name)

	def _set_approval(self, name, status):
		"""Move approval_status the way Desk does: Workflow when present, else direct save."""
		from frappe.model.workflow import apply_workflow, get_transitions, get_workflow_name

		doc = frappe.get_doc("DA Broadcast", name)
		if get_workflow_name("DA Broadcast"):
			action = {"Approved": "Approve", "Rejected": "Reject"}.get(status)
			self.assertIsNotNone(action, status)
			doc.flags.ignore_permissions = True
			allowed = {(t.action or "") for t in get_transitions(doc)}
			self.assertIn(action, allowed, f"Workflow missing {action} from {doc.approval_status}")
			apply_workflow(doc, action)
		else:
			doc.approval_status = status
			doc.flags.ignore_permissions = True
			doc.save()
		return frappe.get_doc("DA Broadcast", name)

	def _team_total(self, user, **area):
		"""How many agents the My Team list (POST /da-agents) shows ``user`` for the area."""
		with as_user(user):
			return agents_api.list_da_agents(limit=1, **area)["meta"]["total"]

	def _rows(self, user):
		return frappe.get_all(
			"DA Notification", filters={"user": user, "kind": "Broadcast"}, fields=["title", "event", "read"]
		)

	# -- request and jobs ---------------------------------------------------

	def test_the_request_only_saves_the_record_and_queues_the_log_job(self):
		with as_user(COMMS_NATIONAL):
			out = svc.broadcast(title="Queued only", woreda="ET04-W01")
		self.assertEqual((out["delivery_status"], out["recipients"]), ("Queued", 1))
		self.assertEqual(self._rows(DA_W01), [])
		doc = frappe.get_doc("DA Broadcast", out["broadcast_id"])
		self.assertEqual((doc.logs_ready, doc.delivery_log), (0, []))
		job = self.enqueue.call_args
		self.assertTrue(job.args[0].endswith("broadcast_delivery.build_recipient_logs"))
		self.assertEqual(
			(job.kwargs["broadcast_name"], job.kwargs["enqueue_after_commit"]), (out["broadcast_id"], True)
		)

	def test_sms_waits_for_the_logs_and_is_never_queued_twice(self):
		with (
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(delivery, "queue_sms", return_value="OAN-MSG-1") as queue_sms,
		):
			with as_user(COMMS_NATIONAL):
				name = svc.broadcast(title="Two stages", region="ET04", channels=["sms"])["broadcast_id"]
			delivery.queue_broadcast_sms(name)  # the logs are not ready
			queue_sms.assert_not_called()

			self.enqueue.reset_mock()
			delivery.build_recipient_logs(name)
			queue_sms.assert_not_called()
			row = frappe.db.get_value("DA Broadcast", name, ["logs_ready", "logs_ready_at"], as_dict=True)
			self.assertEqual(row.logs_ready, 1)
			self.assertIsNotNone(row.logs_ready_at)
			self.assertTrue(self.enqueue.call_args.args[0].endswith("queue_broadcast_sms"))

			delivery.queue_broadcast_sms(name)
			frappe.db.set_value("DA Broadcast", name, "delivery_status", "Failed")
			delivery.queue_broadcast_sms(name)  # taken up again: the row has its OAN Message
		queue_sms.assert_called_once()
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Completed")

	def test_the_job_reads_the_agents_as_the_sender(self):
		with as_user(COMMS_W01):
			name = svc.broadcast(title="As sender", woreda="ET04-W01")["broadcast_id"]
		readers = []
		query = delivery.team_agents

		def spy(*args, **kw):
			readers.append(frappe.session.user)
			return query(*args, **kw)

		with patch.object(delivery, "team_agents", side_effect=spy):
			delivery.build_recipient_logs(name)
		self.assertEqual(readers, [COMMS_W01])
		self.assertEqual(frappe.session.user, "Administrator")

	# -- scope resolution ---------------------------------------------------

	def test_national_comms_broadcast_all(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="Fertiliser vouchers", body="Collect at the Woreda office.")
		# The count is the sender's My Team list, every area.
		self.assertEqual(out["recipients"], self._team_total(ctx))
		self.assertGreaterEqual(out["recipients"], 3)
		for u in (DA_W01, DA_W02, DA_ET03):
			rows = self._rows(u)
			self.assertEqual(len(rows), 1)
			self.assertEqual(rows[0].title, "Fertiliser vouchers")
			self.assertEqual(rows[0].event, f"broadcast:{out['broadcast_id']}")
			self.assertFalse(rows[0].read)
		self.assertEqual(self._rows(SUP), [])  # only DAs receive broadcasts

	def test_woreda_scope_reaches_only_that_woreda(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="W01 meeting", woreda="ET04-W01")
		self.assertEqual(out["recipients"], self._team_total(ctx, woreda=["ET04-W01"]))
		self.assertEqual(len(self._rows(DA_W01)), 1)
		self.assertEqual(self._rows(DA_W02), [])
		self.assertEqual(self._rows(DA_ET03), [])

	def test_region_scope(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="ET04 notice", region="ET04")
		self.assertEqual(out["recipients"], self._team_total(ctx, region=["ET04"]))
		for u in (DA_W01, DA_W02):
			self.assertEqual(len(self._rows(u)), 1)
		self.assertEqual(self._rows(DA_ET03), [])

	def test_a_node_that_is_not_a_development_agent_is_not_a_recipient(self):
		"""As in the My Team list: only nodes whose position is a Development Agent one."""
		frappe.db.set_value("DA Hierarchy", DA_W02, "designation", BOSS_POS)
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="Agents only", region="ET04")
		self.assertEqual(out["recipients"], self._team_total(ctx, region=["ET04"]))
		self.assertEqual(len(self._rows(DA_W01)), 1)
		self.assertEqual(self._rows(DA_W02), [])

	# -- sender scope rule (deny, never widen) -------------------------------

	def test_scoped_comms_cannot_broadcast_all(self):
		ctx = COMMS_W01
		with self.assertRaises(frappe.PermissionError):
			with as_user(ctx):
				self._send(title="x")

	def test_scoped_comms_cannot_target_other_woreda(self):
		ctx = COMMS_W01
		with self.assertRaises(frappe.PermissionError):
			with as_user(ctx):
				self._send(title="x", woreda="ET04-W02")

	def test_scoped_comms_can_target_own_woreda(self):
		ctx = COMMS_W01
		with as_user(ctx):
			out = self._send(title="own woreda", woreda="ET04-W01")
		self.assertEqual(out["recipients"], self._team_total(ctx, woreda=["ET04-W01"]))
		self.assertEqual(len(self._rows(DA_W01)), 1)

	def test_kebele_scope_reaches_only_the_das_posted_there(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="K01 meeting", kebele=KEBELE_W01)
		self.assertEqual(out["recipients"], 1)
		self.assertEqual(len(self._rows(DA_W01)), 1)
		self.assertEqual(self._rows(DA_W02), [])
		self.assertEqual(self._rows(DA_ET03), [])

	def test_kebele_with_no_agent_in_the_team_list_is_rejected(self):
		frappe.db.set_value("DA Hierarchy", DA_W02, "kebele", None)
		ctx = COMMS_NATIONAL
		with self.assertRaises(frappe.ValidationError):
			with as_user(ctx):
				self._send(title="x", kebele=KEBELE_W02)

	def test_scoped_comms_kebele_follows_its_woreda(self):
		ctx = COMMS_W01
		with as_user(ctx):
			out = self._send(title="own kebele", kebele=KEBELE_W01)
		self.assertEqual(out["recipients"], 1)
		with self.assertRaises(frappe.PermissionError):
			with as_user(ctx):
				self._send(title="x", kebele=KEBELE_W02)

	def test_da_can_target_own_kebele(self):
		ctx = DA_W01
		with as_user(ctx):
			out = svc.broadcast(title="own kebele", kebele=KEBELE_W01)
		self.assertEqual(out["approval_status"], "Pending")
		self.assertEqual(out["recipients"], 1)
		self.assertIsNone(out["delivery_status"])
		self.assertFalse(out["can_send"])
		self.assertEqual(self._rows(DA_W02), [])
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		with as_user(ctx):
			sent = svc.send_broadcast(out["broadcast_id"])
		self._run_jobs(sent["broadcast_id"])
		self.assertEqual(len(self._rows(DA_W01)), 1)
		self.assertEqual(self._rows(DA_W02), [])

	def test_da_cannot_target_other_kebele(self):
		ctx = DA_W01
		with self.assertRaises(frappe.PermissionError):
			with as_user(ctx):
				svc.broadcast(title="x", kebele=KEBELE_W02)

	def test_da_cannot_broadcast_wider_than_their_grant(self):
		# A scoped grant (Region ET04 / Woreda ET04-W01) bounds where the DA may broadcast.
		ctx = DA_W01
		for area in ({}, {"woreda": "ET04-W09"}, {"region": "ET03"}):
			with self.assertRaises(frappe.PermissionError):
				with as_user(ctx):
					svc.broadcast(title="x", **area)

	def test_da_without_a_kebele_cannot_broadcast(self):
		ctx = DA_ET03
		with self.assertRaises(frappe.PermissionError):
			with as_user(ctx):
				svc.broadcast(title="x", kebele=KEBELE_W01)

	def test_da_submit_stays_pending_until_send(self):
		self.enqueue.reset_mock()
		with as_user(DA_W01):
			out = svc.broadcast(title="Wait for approve", kebele=KEBELE_W01)
		self.assertEqual(out["approval_status"], "Pending")
		self.assertFalse(out["can_send"])
		self.enqueue.assert_not_called()
		self.assertEqual(self._rows(DA_W01), [])
		with self.assertRaises(frappe.ValidationError):
			with as_user(DA_W01):
				svc.send_broadcast(out["broadcast_id"])

		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		titles = frappe.get_all(
			"DA Notification",
			filters={"user": DA_W01, "kind": "Approval", "event": "broadcast_approved"},
			pluck="title",
		)
		self.assertTrue(titles)
		with as_user(DA_W01):
			rows, _meta = svc.list_broadcasts(limit=50)
			row = next(r for r in rows if r["broadcast_id"] == out["broadcast_id"])
			self.assertTrue(row["can_send"])
			sent = svc.send_broadcast(out["broadcast_id"])
		self.assertEqual(sent["delivery_status"], "Queued")
		self.assertFalse(sent["can_send"])
		self._run_jobs(sent["broadcast_id"])
		self.assertEqual([r.title for r in self._rows(DA_W01)], ["Wait for approve"])

	def test_da_reject_notifies_and_blocks_send(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Will reject", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Rejected")
		self.assertTrue(
			frappe.get_all(
				"DA Notification",
				filters={"user": DA_W01, "kind": "Approval", "event": "broadcast_rejected"},
			)
		)
		with self.assertRaises(frappe.ValidationError):
			with as_user(DA_W01):
				svc.send_broadcast(out["broadcast_id"])

	def test_unrelated_da_cannot_send_approved_broadcast(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Not other DA", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		with self.assertRaises(frappe.PermissionError):
			with as_user(DA_W02):
				svc.send_broadcast(out["broadcast_id"])

	def test_respective_supervisor_can_send_and_notifies_owner(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Sup will send", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		frappe.db.delete(
			"DA Notification",
			{"user": DA_W01, "event": "broadcast_live", "reference_name": out["broadcast_id"]},
		)
		with as_user(SUP):
			self.assertTrue(svc._can_send_broadcast(frappe.get_doc("DA Broadcast", out["broadcast_id"])))
			sent = svc.send_broadcast(out["broadcast_id"])
		self.assertEqual(sent["delivery_status"], "Queued")
		self.assertFalse(sent["can_send"])
		live = frappe.get_all(
			"DA Notification",
			filters={
				"user": DA_W01,
				"kind": "Broadcast",
				"event": "broadcast_live",
				"reference_name": out["broadcast_id"],
			},
			fields=["title"],
		)
		self.assertEqual(len(live), 1)
		self.assertEqual(live[0].title, "Your broadcast is live")

	def test_unrelated_supervisor_cannot_send(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Wrong woreda sup", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		with self.assertRaises(frappe.PermissionError):
			with as_user(SUP_OTHER):
				svc.send_broadcast(out["broadcast_id"])

	def test_admin_can_send_and_notifies_owner(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Admin will send", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		frappe.db.delete(
			"DA Notification",
			{"user": DA_W01, "event": "broadcast_live", "reference_name": out["broadcast_id"]},
		)
		with as_user(ADMIN):
			sent = svc.send_broadcast(out["broadcast_id"])
		self.assertEqual(sent["delivery_status"], "Queued")
		self.assertTrue(
			frappe.get_all(
				"DA Notification",
				filters={
					"user": DA_W01,
					"kind": "Broadcast",
					"event": "broadcast_live",
					"reference_name": out["broadcast_id"],
				},
			)
		)

	def test_owner_send_does_not_emit_broadcast_live(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Owner sends self", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		frappe.db.delete(
			"DA Notification",
			{"user": DA_W01, "event": "broadcast_live", "reference_name": out["broadcast_id"]},
		)
		with as_user(DA_W01):
			svc.send_broadcast(out["broadcast_id"])
		self.assertFalse(
			frappe.get_all(
				"DA Notification",
				filters={
					"user": DA_W01,
					"event": "broadcast_live",
					"reference_name": out["broadcast_id"],
				},
			)
		)

	def test_second_send_is_refused(self):
		with as_user(DA_W01):
			out = svc.broadcast(title="Once only", kebele=KEBELE_W01)
		frappe.set_user("Administrator")
		self._set_approval(out["broadcast_id"], "Approved")
		with as_user(DA_W01):
			svc.send_broadcast(out["broadcast_id"])
		with self.assertRaises(frappe.ValidationError):
			with as_user(DA_W01):
				svc.send_broadcast(out["broadcast_id"])
		with self.assertRaises(frappe.ValidationError):
			with as_user(SUP):
				svc.send_broadcast(out["broadcast_id"])

	def test_privileged_create_still_queues_immediately(self):
		with as_user(COMMS_NATIONAL):
			out = svc.broadcast(title="Comms immediate", woreda="ET04-W01")
		self.assertEqual(out["approval_status"], "Approved")
		self.assertEqual(out["delivery_status"], "Queued")
		self.assertFalse(out["can_send"])
		job = self.enqueue.call_args
		self.assertTrue(job.args[0].endswith("broadcast_delivery.build_recipient_logs"))

	def test_source_is_stored_on_the_notification(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			self._send(title="Heavy rain", woreda="ET04-W01", source="Weather")
		with as_user(DA_W01):
			rows, _meta = svc.list_notifications(limit=100)
		self.assertEqual([r["source"] for r in rows if r["title"] == "Heavy rain"], ["Weather"])

	def test_unknown_source_is_rejected(self):
		ctx = COMMS_NATIONAL
		with self.assertRaises(frappe.ValidationError):
			with as_user(ctx):
				self._send(title="x", woreda="ET04-W01", source="Random")

	def test_a_sender_without_area_grants_may_broadcast_to_all(self):
		ctx = "Administrator"
		with as_user(ctx):
			out = self._send(title="admin all")
		self.assertEqual(out["recipients"], self._team_total(ctx))

	def test_broadcast_record_written(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="recorded", body="b", href="/notifications", region="ET04")
		row = frappe.db.get_value(
			"DA Broadcast",
			{"title": "recorded", "owner": ctx},
			["name", "owner", "region", "zone", "woreda", "kebele", "recipients", "href"],
			as_dict=True,
		)
		self.assertEqual(out["broadcast_id"], row.name)
		# Who sent it is Frappe's own owner; the area is the Region Link, with nothing below it.
		self.assertEqual(row.owner, COMMS_NATIONAL)
		self.assertEqual((row.region, row.zone, row.woreda, row.kebele), ("ET04", None, None, None))
		self.assertEqual(
			(row.recipients, row.href),
			(self._team_total(ctx, region=["ET04"]), "/notifications"),
		)

	def test_record_keeps_the_area_the_recipient_group_and_the_channels(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			self._send(title="area woreda", woreda="ET04-W01")
			self._send(title="area all")
		fields = ["region", "zone", "woreda", "kebele", "recipient_group", "in_app", "sms", "telegram"]
		row = frappe.db.get_value(
			"DA Broadcast", {"title": "area woreda", "owner": ctx}, fields, as_dict=True
		)
		# The level picked and the levels above it; nothing below it.
		self.assertEqual(
			(row.region, row.zone, row.woreda, row.kebele), ("ET04", "ET04-Z01", "ET04-W01", None)
		)
		self.assertEqual(
			(row.recipient_group, row.in_app, row.sms, row.telegram), ("Development Agents", 1, 0, 0)
		)
		everywhere = frappe.db.get_value(
			"DA Broadcast", {"title": "area all", "owner": ctx}, fields, as_dict=True
		)
		self.assertEqual(
			(everywhere.region, everywhere.zone, everywhere.woreda, everywhere.kebele), (None,) * 4
		)

	def test_sms_is_queued_for_each_agent_with_a_mobile_number(self):
		ctx = COMMS_NATIONAL
		with (
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(delivery, "queue_sms", return_value="OAN-MSG-1") as queue_sms,
			as_user(ctx),
		):
			out = self._send(
				title="Rain alert",
				body="Heavy rain tonight.",
				region="ET04",
				channels=["sms"],
			)
		# Two agents in the Region, one of them with a mobile number.
		self.assertEqual(out["recipients"], self._team_total(ctx, region=["ET04"]))
		queue_sms.assert_called_once()
		sent = queue_sms.call_args.kwargs
		self.assertEqual(
			(sent["recipient"], sent["text"], sent["purpose"], sent["reference_doctype"]),
			(MOBILE_W01, "Heavy rain tonight.", "broadcast", "DA Broadcast"),
		)
		row = frappe.db.get_value(
			"DA Broadcast", out["broadcast_id"], ["name", "in_app", "sms"], as_dict=True
		)
		self.assertEqual((sent["reference_name"], row.in_app, row.sms), (row.name, 0, 1))
		# SMS alone: nothing in the bell.
		self.assertEqual(self._rows(DA_W01), [])

	def test_in_app_and_sms_go_out_together(self):
		with (
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(delivery, "queue_sms", return_value="OAN-MSG-1") as queue_sms,
			as_user(COMMS_NATIONAL),
		):
			out = self._send(title="Both", woreda="ET04-W01", channels=["sms", "in_app"])
		self.assertEqual(out["recipients"], 1)
		queue_sms.assert_called_once()
		self.assertEqual([r.title for r in self._rows(DA_W01)], ["Both"])

	# -- delivery log ---------------------------------------------------------

	def _log(self, title):
		name = frappe.db.get_value("DA Broadcast", {"title": title, "owner": COMMS_NATIONAL})
		return name, {r.user: r for r in frappe.get_doc("DA Broadcast", name).delivery_log}

	def _oan_message(self, broadcast, log_row, status):
		"""The OAN Message of a log row, in the state OAN Messaging has recorded."""
		doc = frappe.get_doc(
			{
				"doctype": "OAN Message",
				"channel": "SMS",
				"recipient": MOBILE_W01,
				"text": "x",
				"purpose": "broadcast",
				"status": status,
				"source_reference": log_row.name,
				"reference_doctype": "DA Broadcast",
				"reference_name": broadcast,
				"event": svc.BROADCAST_SENT,
			}
		).insert(ignore_permissions=True, ignore_links=True)
		self.addCleanup(frappe.db.delete, "OAN Message", {"name": doc.name})
		frappe.db.set_value(delivery.AGENT_LOG, log_row.name, "oan_message", doc.name)

	def test_delivery_log_has_each_agent_with_status_date_and_time(self):
		with as_user(COMMS_NATIONAL):
			out = self._send(title="Log in-app", region="ET04")
		_name, log = self._log("Log in-app")
		self.assertEqual(len(log), out["recipients"])
		row = log[DA_W01]
		da_id = frappe.db.get_value("User", DA_W01, "username")  # the DA-ID the My Team list shows
		self.assertEqual((row.da_id, row.status, str(row.sent_date)), (da_id, "Sent", today()))
		self.assertEqual(row.phone, MOBILE_W01)
		self.assertIsNotNone(row.sent_time)
		self.assertNotIn(DA_ET03, log)

	def test_delivery_log_follows_the_sms(self):
		with (
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(delivery, "queue_sms", return_value="OAN-MSG-1"),
			as_user(COMMS_NATIONAL),
		):
			self._send(title="Log sms", region="ET04", channels=["sms"])
			self._send(title="Log both", woreda="ET04-W01", channels=["in_app", "sms"])
		name, log = self._log("Log sms")
		self.assertEqual((log[DA_W01].status, log[DA_W02].status), ("Queued", "Not sent"))
		self.assertIsNone(log[DA_W02].sent_date)

		both, both_log = self._log("Log both")
		self._oan_message(name, log[DA_W01], "Delivered")
		self._oan_message(both, both_log[DA_W01], "Failed")
		delivery.sync_sms_status()
		log = self._log("Log sms")[1]
		self.assertEqual((log[DA_W01].status, log[DA_W02].status), ("Delivered", "Not sent"))
		# The bell has it, so a failed SMS does not make the row Failed.
		self.assertEqual(self._log("Log both")[1][DA_W01].status, "Sent")

	def _queue_by_channel(self, **message):
		"""OAN Messaging: an SMS name, or for Telegram by phone one name per phone."""
		if message.get("channel") == "Telegram":
			return [f"OAN-TG-{i}" for i, _ in enumerate(message["recipient"])]
		return "OAN-MSG-1"

	def test_delivery_log_follows_telegram(self):
		with (
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(delivery, "queue_sms", side_effect=self._queue_by_channel) as queue_sms,
			as_user(COMMS_NATIONAL),
		):
			self._send(title="Log telegram", region="ET04", channels=["telegram"])
			self._send(title="Log in-app telegram", woreda="ET04-W01", channels=["in_app", "telegram"])
		telegram_calls = [c.kwargs for c in queue_sms.call_args_list]
		self.assertTrue(all((c["channel"], c["by"]) == ("Telegram", "phone") for c in telegram_calls))
		self.assertIn(MOBILE_W01, telegram_calls[0]["recipient"])

		name, log = self._log("Log telegram")
		w01, w02 = log[DA_W01], log[DA_W02]
		# Telegram alone: no SMS / In-App state; W02 has no phone to look a chat up by.
		self.assertEqual(
			(w01.status, w01.telegram_status, w02.status, w02.telegram_status), ("", "Queued", "", "Not sent")
		)
		self.assertTrue(w01.telegram_message.startswith("OAN-TG-"))
		self.assertEqual(str(w01.sent_date), today())
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Completed")
		self.assertEqual([r.title for r in self._rows(DA_W01)], ["Log in-app telegram"])  # only In-App rings

		both = self._log("Log in-app telegram")[1][DA_W01]
		self.assertEqual((both.status, both.telegram_status), ("Sent", "Queued"))

		message = frappe.get_doc(
			{
				"doctype": "OAN Message",
				"channel": "Telegram",
				"recipient": "100200300",
				"text": "x",
				"purpose": "broadcast",
				"status": "Sent",
				"source_reference": f"{name}:telegram",
				"reference_doctype": "DA Broadcast",
				"reference_name": name,
				"event": svc.BROADCAST_SENT,
			}
		).insert(ignore_permissions=True, ignore_links=True)
		self.addCleanup(frappe.db.delete, "OAN Message", {"name": message.name})
		frappe.db.set_value(delivery.AGENT_LOG, w01.name, "telegram_message", message.name)
		delivery.sync_sms_status()
		row = self._log("Log telegram")[1][DA_W01]
		self.assertEqual((row.status, row.telegram_status), ("", "Sent"))

	def test_telegram_is_refused_when_it_cannot_be_sent(self):
		with patch.object(delivery, "queue_sms") as queue_sms, as_user(COMMS_NATIONAL):
			with patch.object(svc, "sms_enabled", side_effect=lambda channel: channel == "SMS"):
				with self.assertRaises(frappe.ValidationError):
					self._send(title="tg off", woreda="ET04-W01", channels=["telegram"])
			with patch.object(svc, "sms_enabled", return_value=True):
				with self.assertRaises(frappe.ValidationError):
					self._send(title="tg long", body="x" * 4097, woreda="ET04-W01", channels=["telegram"])
		queue_sms.assert_not_called()

	def test_delivery_log_is_not_open_to_the_recipients(self):
		meta = frappe.get_meta("DA Broadcast")
		level = meta.get_field("delivery_log").permlevel
		self.assertIn(level, meta.get_permlevel_access("read", user=SUP))
		self.assertNotIn(level, meta.get_permlevel_access("read", user=DA_W01))

	def test_an_sms_oan_messaging_does_not_queue_is_not_sent(self):
		with (
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(delivery, "queue_sms", return_value=None),
			as_user(COMMS_NATIONAL),
		):
			self._send(title="Refused", woreda="ET04-W01", channels=["sms"])
		row = self._log("Refused")[1][DA_W01]
		self.assertEqual((row.status, row.sent_date), ("Not sent", None))

	def test_sms_is_refused_when_it_cannot_be_sent(self):
		ctx = COMMS_NATIONAL
		with patch.object(delivery, "queue_sms") as queue_sms:
			# SMS not set up on the site.
			with patch.object(svc, "sms_enabled", return_value=False):
				with self.assertRaises(frappe.ValidationError), as_user(ctx):
					self._send(title="sms off", woreda="ET04-W01", channels=["sms"])
			# Longer than one SMS part.
			with patch.object(svc, "sms_enabled", return_value=True):
				with self.assertRaises(frappe.ValidationError), as_user(ctx):
					self._send(
						title="sms long",
						body="x" * 161,
						woreda="ET04-W01",
						channels=["sms"],
					)
		queue_sms.assert_not_called()
		self.assertEqual(
			frappe.db.count("DA Broadcast", {"title": ("in", ("sms off", "sms long")), "owner": ctx}), 0
		)

	def test_farmers_in_app_and_unknown_channels_are_refused(self):
		"""Farmers have no bell, and only the known channels go out."""
		ctx = COMMS_NATIONAL
		for refused in (
			{"recipient_group": "Farmers"},
			{"recipient_group": "Everyone"},
			{"channels": ["pigeon"]},
			{"channels": "in_app"},
		):
			with self.assertRaises(frappe.ValidationError, msg=refused):
				with as_user(ctx):
					self._send(title="x", woreda="ET04-W01", **refused)
		self.assertEqual(frappe.db.count("DA Broadcast", {"title": "x", "owner": ctx}), 0)
		with as_user(ctx):
			self._send(
				title="x",
				woreda="ET04-W01",
				recipient_group="Development Agents",
				channels=["in_app"],
			)

	def test_a_failed_log_job_keeps_nothing_and_is_taken_up_again(self):
		"""Atomic: if it stops half-way, neither the log nor partial notifications remain."""
		with as_user(COMMS_NATIONAL):
			name = svc.broadcast(title="partial", region="ET04")["broadcast_id"]
		real_notify, real_rollback = svc.notify, frappe.db.rollback
		calls = []

		def flaky(user, **kw):
			calls.append(user)
			if len(calls) == 2:
				raise RuntimeError("boom")
			return real_notify(user, **kw)

		# The job's rollback, back to where its transaction started.
		frappe.db.savepoint("job_start")
		with (
			patch.object(svc, "notify", side_effect=flaky),
			patch.object(frappe.db, "rollback", lambda: real_rollback(save_point="job_start")),
			self.assertRaises(RuntimeError),
		):
			delivery.build_recipient_logs(name)
		doc = frappe.get_doc("DA Broadcast", name)
		self.assertEqual((doc.delivery_status, doc.logs_ready, doc.delivery_log), ("Failed", 0, []))
		for u in (DA_W01, DA_W02):
			self.assertEqual(self._rows(u), [])

		self.enqueue.reset_mock()
		delivery.resume_unfinished()
		self.assertIn(name, [c.kwargs["broadcast_name"] for c in self.enqueue.call_args_list])
		delivery.build_recipient_logs(name)
		for u in (DA_W01, DA_W02):
			self.assertEqual(len(self._rows(u)), 1)

	# -- validation + audit ---------------------------------------------------

	def test_validation(self):
		ctx = COMMS_NATIONAL
		with self.assertRaises(frappe.ValidationError):
			with as_user(ctx):
				self._send(title="")
		with self.assertRaises(frappe.ValidationError):
			with as_user(ctx):
				self._send(title="x", woreda=["ET04-W01"])  # not a code

	def test_levels_above_the_target_must_be_its_parents(self):
		"""The form sends every level picked; the lowest is the target."""
		with as_user(COMMS_NATIONAL):
			out = self._send(title="full path", region="ET04", zone="ET04-Z01", woreda="ET04-W01", kebele="")
			self.assertEqual(
				[out[level] for level in geo.LEVEL_DOCTYPE], ["ET04", "ET04-Z01", "ET04-W01", None]
			)
			with self.assertRaises(frappe.ValidationError):
				self._send(title="mixed path", region="ET03", woreda="ET04-W01")
		self.assertEqual(self._rows(DA_W02), [])
		self.assertEqual(frappe.db.count("DA Broadcast", {"title": "mixed path"}), 0)

	def test_api_refuses_the_former_scope_parameters(self):
		"""Ignoring them would turn a one-Woreda broadcast into one to every area."""
		frappe.set_user(COMMS_NATIONAL)
		frappe.form_dict.update({"title": "old client", "scope": "woreda", "scope_value": "ET04-W01"})
		self.assertEqual(api.broadcast()["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		self.assertEqual(self._rows(DA_W01), [])

	def test_href_must_be_a_portal_path(self):
		ctx = COMMS_NATIONAL
		for bad in ("https://evil.example/x", "//evil.example", "notifications", "/a b"):
			with self.assertRaises(frappe.ValidationError, msg=bad):
				with as_user(ctx):
					self._send(title="x", href=bad)
		with as_user(ctx):
			out = self._send(title="ok", href=" /notifications ")
		self.assertEqual(out["recipients"], self._team_total(ctx))

	def test_area_with_no_active_da_is_rejected(self):
		"""A typo in an area code must not silently send to nobody."""
		ctx = COMMS_NATIONAL
		with self.assertRaises(frappe.ValidationError):
			with as_user(ctx):
				self._send(title="x", woreda="ET99-W99")
		self.assertEqual(frappe.db.count("DA Broadcast", {"woreda": "ET99-W99"}), 0)

	def test_audit_event_written(self):
		ctx = COMMS_NATIONAL
		with as_user(ctx):
			out = self._send(title="audited", woreda="ET04-W01")
		rows = frappe.get_all(
			"DA Audit Event",
			filters={"action": svc.BROADCAST_SENT, "entity_name": out["broadcast_id"]},
			fields=["user", "decision", "details"],
		)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].user, COMMS_NATIONAL)
		self.assertEqual(rows[0].decision, "allowed")
		# A JSON column reads back as a string on MariaDB and as a dict on PostgreSQL.
		self.assertEqual(frappe.parse_json(rows[0].details)["recipients"], out["recipients"])

	# -- API ------------------------------------------------------------------

	def test_api_requires_comms_or_admin(self):
		frappe.set_user(DA_W01)
		frappe.form_dict.update({"title": "nope"})
		out = api.broadcast()
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 403)

	def test_api_sends_and_shows_in_bell(self):
		team = self._team_total(COMMS_NATIONAL)
		frappe.set_user(COMMS_NATIONAL)
		frappe.form_dict.update({"title": "Bell check", "body": "hello"})
		out = api.broadcast()
		self.assertEqual(out["data"]["recipients"], team)
		self.assertEqual(out["data"]["evidence"], [])
		self._run_jobs(out["data"]["broadcast_id"])

		frappe.set_user(DA_W01)
		frappe.form_dict.clear()
		listed = api.list_notifications(unread="1", limit=10)
		titles = [r["title"] for r in listed["data"]]
		self.assertIn("Bell check", titles)
		self.assertGreaterEqual(listed["meta"]["unread_count"], 1)

	# -- Garage evidence ------------------------------------------------------

	def test_broadcast_evidence_stored_in_garage(self):
		png = _png()
		g1, g2, g3 = _garage_patches()
		with g1, g2, g3, as_user(COMMS_NATIONAL):
			out = self._send(
				title="With evidence",
				woreda="ET04-W01",
				files=[BroadcastEvidenceFile("plot.png", png)],
			)
		self.assertEqual(len(out["evidence"]), 1)
		self.assertEqual(out["evidence"][0]["file_name"], "plot.png")
		doc_id = out["evidence"][0]["document_id"]
		row = frappe.db.get_value(
			"DA Broadcast Attachment",
			doc_id,
			["file", "file_name", "parent"],
			as_dict=True,
		)
		self.assertTrue(row.file.startswith("s3://da-docs/da-services/"))
		self.assertEqual(row.file_name, "plot.png")
		notif = frappe.get_all(
			"DA Notification",
			filters={"user": DA_W01, "kind": "Broadcast", "title": "With evidence"},
			fields=["reference_doctype", "reference_name"],
			limit_page_length=1,
		)[0]
		self.assertEqual(notif.reference_doctype, "DA Broadcast")
		self.assertEqual(notif.reference_name, row.parent)
		with as_user(DA_W01):
			rows, _meta = svc.list_notifications(limit=50)
		match = next(r for r in rows if r["title"] == "With evidence")
		self.assertEqual(match["reference_doctype"], "DA Broadcast")
		self.assertEqual(match["reference_name"], row.parent)
		self.assertEqual(match["evidence"], [{"document_id": doc_id, "file_name": "plot.png"}])

	def test_broadcast_rejects_bad_evidence_type(self):
		g1, g2, g3 = _garage_patches()
		with g1, g2, g3, self.assertRaises(frappe.ValidationError):
			with as_user(COMMS_NATIONAL):
				svc.broadcast(
					title="bad file",
					woreda="ET04-W01",
					files=[BroadcastEvidenceFile("notes.docx", b"not-an-image")],
				)
		self.assertEqual(frappe.db.count("DA Broadcast", {"title": "bad file"}), 0)

	def test_multipart_channels_json_string_with_evidence(self):
		"""Form ``channels`` as a JSON list string works with Garage evidence (SMS + in_app)."""
		png = _png()
		g1, g2, g3 = _garage_patches()
		fake_request = SimpleNamespace(
			get_json=lambda silent=True: None,
			files=None,
			form=None,
		)
		with (
			g1,
			g2,
			g3,
			patch.object(svc, "sms_enabled", return_value=True),
			patch.object(
				api, "_read_broadcast_uploads", return_value=[BroadcastEvidenceFile("plot.png", png)]
			),
			patch.object(frappe, "request", fake_request),
			as_user(COMMS_NATIONAL),
		):
			frappe.form_dict.clear()
			frappe.form_dict.update(
				{
					"title": "SMS with evidence",
					"body": "Short SMS body",
					"woreda": "ET04-W01",
					"channels": '["sms", "in_app"]',
				}
			)
			resp = api.broadcast()
			self.assertEqual(resp.get("status"), "success", resp)
			out = resp["data"]
		self.assertEqual(len(out["evidence"]), 1)
		doc = frappe.get_doc("DA Broadcast", out["broadcast_id"])
		self.assertEqual((int(doc.sms), int(doc.in_app)), (1, 1))

	def test_broadcast_refuses_more_than_five_evidence_files(self):
		class _Part:
			def __init__(self, name):
				self.filename = name

			def read(self):
				return _png()

		parts = [_Part(f"p{i}.png") for i in range(api.MAX_BROADCAST_EVIDENCE_FILES + 1)]
		fake_files = SimpleNamespace(getlist=lambda key: parts if key == "files" else [])
		with (
			patch.object(frappe, "request", SimpleNamespace(files=fake_files)),
			self.assertRaises(frappe.ValidationError) as ctx,
		):
			api._read_broadcast_uploads()
		self.assertIn("At most", str(ctx.exception))

	def test_attach_evidence_deletes_garage_objects_on_failure(self):
		"""A failed second upload must not leave the first Garage object behind."""

		class _FailSecond(_FakeS3Client):
			def __init__(self):
				super().__init__()
				self.puts = 0

			def put_object(self, Bucket, Key, Body, ContentType):
				self.puts += 1
				if self.puts >= 2:
					raise RuntimeError("garage put failed")
				return super().put_object(Bucket, Key, Body, ContentType)

		fake = _FailSecond()
		g1, g2, g3 = _garage_patches(fake)
		try:
			with g1, g2, g3, self.assertRaises(RuntimeError):
				with as_user(COMMS_NATIONAL):
					svc.broadcast(
						title="orphan cleanup",
						woreda="ET04-W01",
						files=[
							BroadcastEvidenceFile("a.png", _png("red")),
							BroadcastEvidenceFile("b.png", _png("blue")),
						],
					)
			self.assertEqual(fake.objects, {})
		finally:
			parents = frappe.get_all("DA Broadcast", filters={"title": "orphan cleanup"}, pluck="name")
			if parents:
				frappe.db.delete("DA Broadcast Attachment", {"parent": ("in", parents)})
				frappe.db.delete("DA Broadcast", {"name": ("in", parents)})

	# -- GET /broadcasts --------------------------------------------------------

	def _listed(self, user, **page):
		"""{title: row} of GET /broadcasts for ``user``, of the broadcasts this test sent."""
		frappe.set_user(user)
		frappe.form_dict.clear()
		listed = broadcasts_api.list_broadcasts(**(page or {"limit": 100}))
		self.assertEqual(listed["status"], "success", listed)
		return {r["title"]: r for r in listed["data"] if r["title"].startswith("List ")}

	def test_a_broadcast_is_listed_for_its_sender_and_its_recipient(self):
		team = self._team_total(COMMS_NATIONAL, woreda=["ET04-W01"])
		frappe.set_user(COMMS_NATIONAL)
		frappe.form_dict.update(
			{
				"title": "List W01",
				"woreda": "ET04-W01",
			}
		)
		sent = api.broadcast()["data"]
		self._run_jobs(sent["broadcast_id"])

		row = self._listed(COMMS_NATIONAL)["List W01"]
		self.assertEqual(
			(row["broadcast_id"], row["zone"], row["recipients"], row["sent_by_me"]),
			(sent["broadcast_id"], "ET04-Z01", team, True),
		)
		self.assertEqual(
			(row["region"], row["woreda"], row["kebele"], row["recipient_group"], row["channels"]),
			("ET04", "ET04-W01", None, "Development Agents", ["in_app"]),
		)
		received = self._listed(DA_W01)["List W01"]
		self.assertFalse(received["sent_by_me"])
		# The recipient's notification names the same broadcast_id.
		self.assertEqual(self._rows(DA_W01)[0].event, f"broadcast:{received['broadcast_id']}")

	def test_each_user_lists_the_broadcasts_of_their_own_area(self):
		with as_user(COMMS_NATIONAL):
			self._send(title="List all")
			self._send(title="List ET04", region="ET04")
			self._send(title="List W01", woreda="ET04-W01")
			self._send(title="List W02", woreda="ET04-W02")
		everything = {"List all", "List ET04", "List W01", "List W02"}
		for user, titles in (
			("Administrator", everything),
			(EXEC, everything),
			(COMMS_NATIONAL, everything),
			(SUP, everything - {"List W02"}),
			(COMMS_W01, everything - {"List W02"}),
			(DA_W01, everything - {"List W02"}),
			(DA_W02, everything - {"List W01"}),
			(DA_ET03, {"List all"}),
		):
			self.assertEqual(set(self._listed(user)), titles, user)

	def test_list_is_paged_newest_first(self):
		with as_user(COMMS_NATIONAL):
			for n in (1, 2, 3):
				self._send(title=f"List {n}", woreda="ET04-W01")
		self.assertEqual(list(self._listed(SUP, limit=2)), ["List 3", "List 2"])
		meta = broadcasts_api.list_broadcasts(limit=2, start=2)["meta"]
		self.assertEqual((meta["limit"], meta["start"]), (2, 2))
		self.assertGreaterEqual(meta["total"], 3)

	# -- roles (DA-626) ---------------------------------------------------------

	def test_supervisor_can_broadcast_in_their_own_woreda_only(self):
		frappe.set_user(SUP)
		frappe.form_dict.update({"title": "From Supervisor", "kebele": KEBELE_W01})
		out = api.broadcast()
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(out["data"]["recipients"], 1)
		self._run_jobs(out["data"]["broadcast_id"])
		self.assertEqual([r.title for r in self._rows(DA_W01)], ["From Supervisor"])

		frappe.form_dict.update({"title": "From Supervisor", "kebele": KEBELE_W02})
		self.assertEqual(api.broadcast()["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 403)

	def test_executive_broadcast_is_queued_without_approval(self):
		frappe.set_user(EXEC)
		frappe.form_dict.update({"title": "From Executive", "kebele": KEBELE_W01})
		out = api.broadcast()
		self.assertEqual(out["status"], "success", out)
		self.assertEqual(
			(out["data"]["approval_status"], out["data"]["delivery_status"]), ("Approved", "Queued")
		)
		self._run_jobs(out["data"]["broadcast_id"])
		self.assertEqual([r.title for r in self._rows(DA_W01)], ["From Executive"])
