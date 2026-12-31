"""Send to Farmers of a KB Article: the request, the farmer rows, the SMS / Telegram and their states."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.services import constants as C
from da_services.services import geo, notifications
from da_services.services import kb_send_delivery as job
from da_services.tests.fixtures import as_user, ensure_geo_masters
from da_services.tests.test_broadcast_farmers import FARMERS, WOREDA, FakeRegistry

TAG = "ZZKBSEND"
SUPERVISOR = "zztest-kb-send-sup@da.local"


class TestKBSendToFarmers(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		self.sms, self.telegram = [], []
		for target, name, value in (
			(notifications, "sms_enabled", lambda channel: True),
			(job, "queue_sms", self._queue_sms),
			(job.broadcast_delivery, "queue_sms", self._queue_telegram),
			(job.broadcast_delivery, "PAGE_SIZE", 2),
			# The jobs commit and roll back their own transaction; here that is the test's.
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
		category = frappe.get_doc({"doctype": "KB Category", "category_name": f"{TAG} Cat"}).insert()
		self.article = self._article(category.name, "Published")
		self.draft = self._article(category.name, "Draft")

	def _article(self, category, status):
		return frappe.get_doc(
			{
				"doctype": "KB Article",
				"title": f"{TAG} {status}",
				"category": category,
				"status": status,
				"languages": [
					{"language": "EN", "title": "Weather", "body": "<p>w</p>"},
					{"language": "አማ", "title": "Weather", "body": "<p>w</p>"},
				],
			}
		).insert()

	def _delete_rows(self):
		frappe.set_user("Administrator")
		articles = frappe.get_all("KB Article", filters={"title": ("like", f"{TAG}%")}, pluck="name")
		requests = frappe.get_all(job.REQUEST, filters={"article": ("in", articles or [""])}, pluck="name")
		frappe.db.delete(job.LOG, {"article": ("in", articles or [""])})
		frappe.db.delete("OAN Message", {"reference_name": ("in", requests or [""])})
		frappe.db.delete(job.REQUEST, {"name": ("in", requests or [""])})
		frappe.db.delete("KB Article", {"name": ("in", articles or [""])})
		frappe.db.delete("KB Category", {"category_name": f"{TAG} Cat"})

	def _queue_sms(self, **message):
		self.sms.append(message)
		return None if message["recipient"].endswith("203") else f"ZZ-KB-MSG-{len(self.sms)}"

	def _queue_telegram(self, **message):
		"""OAN Messaging's Telegram by phone: one entry per phone, None when it has no linked chat."""
		self.telegram.append(message)
		return [
			None if phone.endswith("201") else f"ZZ-KB-TG-{len(self.telegram)}-{i}"
			for i, phone in enumerate(message["recipient"])
		]

	def _send(self, article=None, **kw):
		body = {"message": "Rain expected tomorrow.", "language": "EN", "channels": ["sms"], **kw}
		return job.create_send_request(article or self.article.name, body)

	def _log(self, name):
		rows = frappe.get_all(job.LOG, filters={"send_request": name}, fields=["*"])
		return {r.farmer_id: r for r in rows}

	def test_send_is_queued_then_the_jobs_log_and_message_every_farmer(self):
		out = self._send(woreda=WOREDA, channels=["sms", "telegram"], language="አማ")
		name = out["send_request_id"]
		self.assertEqual(
			(out["delivery_status"], out["channels"], out["woreda"]), ("Queued", ["sms", "telegram"], WOREDA)
		)
		self.assertEqual(self.enqueue.call_args.kwargs["request_name"], name)
		self.assertEqual(self.sms, [])  # nothing goes out inside the request

		reader = FakeRegistry([*FARMERS, {"id": "f9", "phone": "+251911000209", "woreda": "Elsewhere"}])
		job.build_farmer_logs(name, registry=reader)
		job.queue_farmer_sms(name)
		self.assertEqual(reader.filters[0]["woreda_name"], {"eq": geo.display_name("DA Woreda", WOREDA)})
		log = self._log(name)
		# f9 is outside the Woreda; f2 has no phone; f3's SMS was not queued by OAN Messaging.
		self.assertEqual(
			{k: r.status for k, r in log.items()}, {"f1": "Queued", "f2": "Not sent", "f3": "Not sent"}
		)
		self.assertEqual(
			(log["f1"].oan_message, log["f1"].woreda, log["f1"].article),
			("ZZ-KB-MSG-1", WOREDA, self.article.name),
		)
		self.assertEqual([m["recipient"] for m in self.sms], ["+251911000201", "+251911000203"])
		self.assertEqual(
			(self.sms[0]["text"], self.sms[0]["language"], self.sms[0]["reference_name"]),
			("Rain expected tomorrow.", "አማ", name),
		)
		# Telegram: one call for the phones together; f1's phone has no linked chat.
		self.assertEqual(len(self.telegram), 1)
		telegram = self.telegram[0]
		self.assertEqual(
			(telegram["recipient"], telegram["channel"], telegram["by"], telegram["purpose"]),
			(["+251911000201", "+251911000203"], "Telegram", "phone", "broadcast"),
		)
		self.assertEqual(
			(
				telegram["text"],
				telegram["language"],
				telegram["reference_name"],
				telegram["source_reference"],
			),
			("Rain expected tomorrow.", "አማ", name, f"{name}:telegram"),
		)
		self.assertEqual(
			{k: (r.telegram_status, r.telegram_message) for k, r in log.items()},
			{"f1": ("Not sent", None), "f2": ("Not sent", None), "f3": ("Queued", "ZZ-KB-TG-1-1")},
		)
		self.assertEqual(log["f3"].channel, "SMS")
		self.assertEqual(frappe.db.get_value("KB Article", self.article.name, "send_count"), 3)
		row = frappe.db.get_value(job.REQUEST, name, ["delivery_status", "recipients"], as_dict=True)
		self.assertEqual((row.delivery_status, row.recipients), ("Completed", 3))

		# A second run adds no row and sends nothing again.
		frappe.db.set_value(job.REQUEST, name, {"logs_ready": 0, "delivery_status": "Queued"})
		job.build_farmer_logs(name, registry=FakeRegistry(FARMERS))
		job.queue_farmer_sms(name)
		self.assertEqual((len(self._log(name)), len(self.sms), len(self.telegram)), (3, 2, 1))

	def test_telegram_alone_sends_no_sms(self):
		# Longer than one SMS part: only Telegram's limit applies.
		name = self._send(woreda=WOREDA, channels=["telegram"], message="x" * 200)["send_request_id"]
		job.build_farmer_logs(name, registry=FakeRegistry(FARMERS))
		job.queue_farmer_sms(name)
		log = self._log(name)
		self.assertEqual(self.sms, [])
		self.assertEqual(
			{k: (r.status, r.telegram_status, r.channel) for k, r in log.items()},
			{
				"f1": ("", "Not sent", "Telegram"),
				"f2": ("", "Not sent", "Telegram"),
				"f3": ("", "Queued", "Telegram"),
			},
		)
		self.assertEqual(frappe.db.get_value(job.REQUEST, name, "delivery_status"), "Completed")

	def test_telegram_is_refused_when_it_is_not_set_up(self):
		with patch.object(notifications, "sms_enabled", lambda channel: channel == "SMS"):
			with self.assertRaises(frappe.ValidationError):
				self._send(woreda=WOREDA, channels=["telegram"])
			self.assertEqual(self._send(woreda=WOREDA)["channels"], ["sms"])

	def test_telegram_states_are_copied_to_the_rows(self):
		name = self._send(woreda=WOREDA, channels=["telegram"])["send_request_id"]
		job.build_farmer_logs(name, registry=FakeRegistry(FARMERS))
		message = frappe.get_doc(
			{
				"doctype": "OAN Message",
				"channel": "Telegram",
				"status": "Sent",
				"reference_doctype": job.REQUEST,
				"reference_name": name,
				"event": job.KB_SENT,
			}
		).insert(ignore_permissions=True)
		row = self._log(name)["f3"].name
		frappe.db.set_value(job.LOG, row, "telegram_message", message.name)
		job.sync_sms_status()
		self.assertEqual(frappe.db.get_value(job.LOG, row, ["status", "telegram_status"]), ("", "Sent"))

	def test_sms_states_are_copied_to_the_rows(self):
		name = self._send(woreda=WOREDA)["send_request_id"]
		job.build_farmer_logs(name, registry=FakeRegistry(FARMERS))
		message = frappe.get_doc(
			{
				"doctype": "OAN Message",
				"channel": "SMS",
				"status": "Delivered",
				"reference_doctype": job.REQUEST,
				"reference_name": name,
				"event": job.KB_SENT,
			}
		).insert(ignore_permissions=True)
		row = self._log(name)["f1"].name
		frappe.db.set_value(job.LOG, row, "oan_message", message.name)
		job.sync_sms_status()
		self.assertEqual(frappe.db.get_value(job.LOG, row, "status"), "Delivered")

	def test_an_invalid_form_is_refused(self):
		for kw, article in (
			({"message": "x" * 161}, None),  # longer than one SMS part
			({"message": "   "}, None),
			({"channels": []}, None),
			({"channels": ["email"]}, None),
			({"channels": ["telegram"], "message": "x" * 4097}, None),  # longer than Telegram takes
			({"channels": ["sms", "telegram"], "message": "x" * 161}, None),  # the SMS still must fit
			({"language": "FR"}, None),
			({"woreda": "ET99-W99"}, None),  # an unknown area would mean every area
			({}, "draft"),
		):
			with self.subTest(kw=kw, article=article), self.assertRaises(frappe.ValidationError):
				self._send(article=self.draft.name if article else None, **{"woreda": WOREDA, **kw})
		self.enqueue.assert_not_called()

	def test_a_supervisor_cannot_send_outside_their_area(self):
		if not frappe.db.exists("User", SUPERVISOR):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": SUPERVISOR,
					"first_name": "ZZTEST",
					"send_welcome_email": 0,
					"roles": [{"role": C.ROLE_SUPERVISOR}],
				}
			).insert(ignore_permissions=True)
		frappe.get_doc(
			{"doctype": "User Permission", "user": SUPERVISOR, "allow": "DA Woreda", "for_value": WOREDA}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)
		self.addCleanup(frappe.delete_doc, "User", SUPERVISOR, force=True, ignore_permissions=True)
		self.addCleanup(frappe.db.delete, "User Permission", {"user": SUPERVISOR})
		with as_user(SUPERVISOR):
			with self.assertRaises(frappe.PermissionError):
				self._send(woreda="ET04-W02")
			self.assertEqual(self._send(woreda=WOREDA)["woreda"], WOREDA)
