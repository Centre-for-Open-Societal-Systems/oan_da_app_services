"""A broadcast to farmers: the background jobs, the farmer log and the resume."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.integrations.da_farmer_registry import FarmerRegistryError
from da_services.services import broadcast_delivery as job
from da_services.services import constants as C
from da_services.services import geo
from da_services.services import notifications as svc
from da_services.tests.fixtures import as_user, ensure_geo_masters

WOREDA = "ET04-W01"
TITLE = "ZZTEST farmer broadcast"


class FakeRegistry:
	"""The Farmer Registry: the phone number is on the search row, or with ``by_record`` on the record."""

	def __init__(self, farmers, fail_on=None, by_record=False):
		self.farmers, self.fail_on, self.by_record = farmers, fail_on, by_record
		self.filters = []

	def __call__(self, request):
		return request(self)

	def search_in_a_register(self, *, current_page, page_size, filter_by):
		self.filters.append(filter_by)
		start = (current_page - 1) * page_size
		rows = [
			{
				"internal_record_id": f["id"],
				"functional_record_id": f"FR-{f['id']}",
				"record_name": f"Farmer {f['id']}",
				**({} if self.by_record else {"primary_phone_number": f["phone"]}),
				"woreda_name": f.get("woreda") or geo.display_name("DA Woreda", WOREDA),
				**f.get("names", {}),
			}
			for f in self.farmers
		]
		return rows[start : start + page_size], {"number_of_items": len(rows)}

	def get_subject_record(self, farmer_id):
		if farmer_id == self.fail_on:
			raise FarmerRegistryError("down", kind="unavailable")
		return {"primary_phone_number": next(f["phone"] for f in self.farmers if f["id"] == farmer_id)}


FARMERS = [
	{"id": "f1", "phone": "+251911000201"},
	{"id": "f2", "phone": None},
	{"id": "f3", "phone": "+251911000203"},
]


class TestBroadcastFarmers(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		self.sms = []
		for target, name, value in (
			(svc, "sms_enabled", lambda channel: True),
			(job, "queue_sms", self._queue_sms),
			(job, "PAGE_SIZE", 2),
			# The job commits and rolls back its own transaction; here that is the test's.
			(frappe.db, "commit", lambda *a, **k: None),
			(frappe.db, "rollback", lambda *a, **k: None),
		):
			patcher = patch.object(target, name, value)
			patcher.start()
			self.addCleanup(patcher.stop)
		enqueue = patch.object(job.frappe, "enqueue")
		self.enqueue = enqueue.start()
		self.addCleanup(enqueue.stop)
		self.addCleanup(self._delete_rows)

	def _delete_rows(self):
		names = frappe.get_all("DA Broadcast", filters={"title": TITLE}, pluck="name")
		if names:
			frappe.db.delete(job.FARMER_LOG, {"broadcast": ("in", names)})
			frappe.db.delete("OAN Message", {"reference_name": ("in", names)})
			frappe.db.delete("DA Broadcast", {"name": ("in", names)})

	def _queue_sms(self, **message):
		self.sms.append(message)
		if message.get("channel") == "Telegram":  # by phone: one entry per phone; f1 has no linked chat
			return [None if p.endswith("201") else f"ZZ-TG-{i}" for i, p in enumerate(message["recipient"])]
		return f"ZZ-MSG-{len(self.sms)}"

	def _broadcast(self, **kw):
		args = {"title": TITLE, "body": "Seeds.", "recipient_group": "Farmers", "channels": ["sms"], **kw}
		return svc.broadcast(**args)

	def _run_jobs(self, name, registry):
		job.build_recipient_logs(name, registry=registry)
		job.queue_broadcast_sms(name)

	def _log(self, name):
		rows = frappe.get_all(job.FARMER_LOG, filters={"broadcast": name}, fields=["*"])
		return {r.farmer_id: r for r in rows}

	def test_send_is_queued_and_the_jobs_log_and_message_every_farmer(self):
		out = self._broadcast(woreda=WOREDA)
		self.assertEqual((out["delivery_status"], out["recipients"]), ("Queued", 0))
		self.assertEqual(self.enqueue.call_args.kwargs["broadcast_name"], out["broadcast_id"])
		self.assertEqual(self.sms, [])  # nothing goes out inside the request

		reader = FakeRegistry(FARMERS)
		self._run_jobs(out["broadcast_id"], registry=reader)
		log = self._log(out["broadcast_id"])
		self.assertEqual(
			{k: r.status for k, r in log.items()}, {"f1": "Queued", "f2": "Not sent", "f3": "Queued"}
		)
		self.assertEqual(
			(log["f1"].reg_id, log["f1"].phone, log["f1"].woreda), ("FR-f1", "+251911000201", WOREDA)
		)
		self.assertIsNotNone(log["f1"].sent_time)
		self.assertIsNone(log["f2"].sent_date)
		self.assertEqual([m["recipient"] for m in self.sms], ["+251911000201", "+251911000203"])
		self.assertEqual(reader.filters[0]["woreda_name"], {"eq": geo.display_name("DA Woreda", WOREDA)})
		row = frappe.db.get_value(
			"DA Broadcast", out["broadcast_id"], ["delivery_status", "recipients"], as_dict=True
		)
		self.assertEqual((row.delivery_status, row.recipients), ("Completed", 3))

	def test_a_stopped_job_resumes_without_a_second_log_or_sms(self):
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		with self.assertRaises(FarmerRegistryError):
			self._run_jobs(name, registry=FakeRegistry(FARMERS, fail_on="f3", by_record=True))
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Failed")
		self.enqueue.reset_mock()
		job.resume_unfinished()
		self.assertIn(name, [c.kwargs["broadcast_name"] for c in self.enqueue.call_args_list])

		self._run_jobs(name, registry=FakeRegistry(FARMERS))
		self._run_jobs(name, registry=FakeRegistry(FARMERS))  # a finished one does nothing
		self.assertEqual([m["recipient"] for m in self.sms], ["+251911000201", "+251911000203"])
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Completed")

	def test_a_farmer_of_another_woreda_is_never_sent_to(self):
		"""Even when the registry does not apply the filter."""
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		self._run_jobs(
			name,
			registry=FakeRegistry([*FARMERS, {"id": "f9", "phone": "+251911000209", "woreda": "Elsewhere"}]),
		)
		self.assertNotIn("f9", self._log(name))
		self.assertEqual(len(self.sms), 2)

	def test_no_area_reaches_the_whole_my_farmers_list(self):
		name = self._broadcast()["broadcast_id"]
		reader = FakeRegistry([*FARMERS, {"id": "f9", "phone": "+251911000209", "woreda": "Elsewhere"}])
		self._run_jobs(name, registry=reader)
		self.assertEqual(reader.filters[0], {})
		self.assertEqual(set(self._log(name)), {"f1", "f2", "f3", "f9"})

	def test_an_unknown_area_code_is_refused(self):
		"""Recorded, its area would be empty, and the SMS would go to every farmer."""
		for area in ({"woreda": "ET99-W99"}, {"region": "ET04", "kebele": "ET99-K99"}):
			with self.assertRaises(frappe.ValidationError, msg=area):
				self._broadcast(**area)
		self.enqueue.assert_not_called()
		self.assertEqual(frappe.db.count("DA Broadcast", {"title": TITLE}), 0)

	def test_a_supervisor_does_not_read_the_farmers_of_another_area(self):
		user = "zztest-farmer-log-sup@da.local"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "ZZTEST",
					"send_welcome_email": 0,
					"roles": [{"role": C.ROLE_SUPERVISOR}],
				}
			).insert(ignore_permissions=True)
		frappe.get_doc(
			{"doctype": "User Permission", "user": user, "allow": "DA Woreda", "for_value": WOREDA}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)
		self.addCleanup(frappe.delete_doc, "User", user, force=True, ignore_permissions=True)
		self.addCleanup(frappe.db.delete, "User Permission", {"user": user})

		def names(woreda):
			area = geo.ancestors_of_woreda(woreda)
			return {
				f"{level}_name": geo.display_name(geo.LEVEL_DOCTYPE[level], area[level])
				for level in ("region", "zone", "woreda")
			}

		farmers = [
			{"id": "own", "phone": "+251911000201", "names": names(WOREDA)},
			{"id": "other", "phone": "+251911000202", "names": names("ET04-W02")},
			{
				"id": "unmatched",
				"phone": "+251911000203",
				"names": {**names(WOREDA), "woreda_name": "ZZ no such Woreda"},
			},
		]
		for area in ({}, {"region": "ET04"}):
			name = self._broadcast(**area)["broadcast_id"]
			self._run_jobs(name, registry=FakeRegistry(farmers))
			log = self._log(name)
			self.assertEqual(
				{k: (r.region, r.woreda) for k, r in log.items()},
				{"own": ("ET04", WOREDA), "other": ("ET04", "ET04-W02"), "unmatched": ("ET04", None)},
			)
			docs = {k: frappe.get_doc(job.FARMER_LOG, r.name) for k, r in log.items()}
			with as_user(user):
				rows = frappe.get_list(job.FARMER_LOG, filters={"broadcast": name}, pluck="farmer_id")
				readable = {k for k, doc in docs.items() if doc.has_permission("read")}
			# Frappe's User Permissions let an empty Link through: the unmatched farmer is shown.
			self.assertEqual((set(rows), readable), ({"own", "unmatched"}, {"own", "unmatched"}))
			# No area limit: every farmer.
			self.assertEqual(len(frappe.get_list(job.FARMER_LOG, filters={"broadcast": name})), 3)

	def test_the_list_is_the_senders_own(self):
		"""The area goes through the same User Permission filter as GET /farmers, for the sender."""
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		users = []

		def as_sender(_filter_by):
			users.append(frappe.session.user)
			return {}

		with patch.object(job.utils, "apply_geo_user_permissions", side_effect=as_sender) as scoped:
			self._run_jobs(name, registry=FakeRegistry([]))
		self.assertEqual(scoped.call_args.args[0]["woreda_code"], {"eq": WOREDA})
		self.assertEqual(users, [frappe.db.get_value("DA Broadcast", name, "owner")])

	def test_farmers_are_reached_by_sms_or_telegram(self):
		for channels in (None, ["in_app"], ["in_app", "sms"], ["in_app", "telegram"]):
			with self.assertRaises(frappe.ValidationError, msg=channels):
				self._broadcast(woreda=WOREDA, channels=channels)
		self.enqueue.assert_not_called()
		for channels in (["telegram"], ["sms", "telegram"]):
			self.assertEqual(self._broadcast(woreda=WOREDA, channels=channels)["delivery_status"], "Queued")

	def test_sms_and_telegram_go_out_together(self):
		name = self._broadcast(woreda=WOREDA, channels=["sms", "telegram"])["broadcast_id"]
		self._run_jobs(name, registry=FakeRegistry(FARMERS))
		sms = [m for m in self.sms if m.get("channel") != "Telegram"]
		telegram = [m for m in self.sms if m.get("channel") == "Telegram"]
		self.assertEqual([m["recipient"] for m in sms], ["+251911000201", "+251911000203"])
		self.assertEqual(
			[(m["recipient"], m["by"], m["text"], m["source_reference"]) for m in telegram],
			[(["+251911000201", "+251911000203"], "phone", "Seeds.", f"{name}:telegram")],
		)
		log = self._log(name)
		self.assertEqual(
			{k: (r.status, r.telegram_status, r.telegram_message) for k, r in log.items()},
			{
				"f1": ("Queued", "Not sent", None),
				"f2": ("Not sent", "Not sent", None),
				"f3": ("Queued", "Queued", "ZZ-TG-1"),
			},
		)
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Completed")

		# A resumed job queues neither again.
		frappe.db.set_value("DA Broadcast", name, "delivery_status", "Sending")
		job.queue_broadcast_sms(name)
		self.assertEqual(len(self.sms), 3)

	def test_telegram_alone_stamps_the_rows_it_queued(self):
		name = self._broadcast(woreda=WOREDA, channels=["telegram"])["broadcast_id"]
		self._run_jobs(name, registry=FakeRegistry(FARMERS))
		log = self._log(name)
		self.assertEqual({k: r.status for k, r in log.items()}, {"f1": "", "f2": "", "f3": ""})
		self.assertEqual((log["f3"].telegram_status, log["f1"].telegram_status), ("Queued", "Not sent"))
		self.assertIsNotNone(log["f3"].sent_time)
		self.assertIsNone(log["f1"].sent_date)
		self.assertTrue(all(m["channel"] == "Telegram" for m in self.sms))

	def test_telegram_status_is_copied_to_the_log(self):
		name = self._broadcast(woreda=WOREDA, channels=["telegram"])["broadcast_id"]
		self._run_jobs(name, registry=FakeRegistry(FARMERS))
		message = frappe.get_doc(
			{
				"doctype": "OAN Message",
				"channel": "Telegram",
				"recipient": "100200300",
				"text": "x",
				"purpose": "broadcast",
				"status": "Failed",
				"source_reference": f"{name}:telegram",
				"reference_doctype": "DA Broadcast",
				"reference_name": name,
				"event": svc.BROADCAST_SENT,
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value(
			job.FARMER_LOG, {"broadcast": name, "farmer_id": "f3"}, "telegram_message", message.name
		)
		job.sync_sms_status()
		self.assertEqual(self._log(name)["f3"].telegram_status, "Failed")

	def test_sms_status_is_copied_to_the_log(self):
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		self._run_jobs(name, registry=FakeRegistry(FARMERS[:1]))
		message = frappe.get_doc(
			{
				"doctype": "OAN Message",
				"channel": "SMS",
				"recipient": "+251911000201",
				"text": "x",
				"purpose": "broadcast",
				"status": "Delivered",
				"source_reference": f"{name}:f1",
				"reference_doctype": "DA Broadcast",
				"reference_name": name,
				"event": svc.BROADCAST_SENT,
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value(
			job.FARMER_LOG, {"broadcast": name, "farmer_id": "f1"}, "oan_message", message.name
		)
		job.sync_sms_status()
		self.assertEqual(self._log(name)["f1"].status, "Delivered")
