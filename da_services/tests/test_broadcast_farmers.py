"""A broadcast to farmers: the background job, its log and its resume."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.integrations.da_farmer_registry import FarmerRegistryError
from da_services.services import broadcast_farmers as job
from da_services.services import constants as C
from da_services.services import geo
from da_services.services import notifications as svc
from da_services.tests.fixtures import as_user, ensure_geo_masters

WOREDA = "ET04-W01"
TITLE = "ZZTEST farmer broadcast"


class FakeReader:
	"""The Farmer Registry: the phone number is on the search row, or with ``by_record`` on the record."""

	def __init__(self, farmers, fail_on=None, by_record=False):
		self.farmers, self.fail_on, self.by_record = farmers, fail_on, by_record
		self.filters = []

	def read(self, method, *args, **kwargs):
		if method == "search_in_a_register":
			self.filters.append(kwargs["filter_by"])
			start = (kwargs["current_page"] - 1) * kwargs["page_size"]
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
			return rows[start : start + kwargs["page_size"]], {"number_of_items": len(rows)}
		farmer = next(f for f in self.farmers if f["id"] == args[0])
		if farmer["id"] == self.fail_on:
			raise FarmerRegistryError("down", kind="unavailable")
		return {"primary_phone_number": farmer["phone"]}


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
			frappe.db.delete(job.LOG, {"broadcast": ("in", names)})
			frappe.db.delete("OAN Message", {"reference_name": ("in", names)})
			frappe.db.delete("DA Broadcast", {"name": ("in", names)})

	def _queue_sms(self, **message):
		self.sms.append(message)
		return f"ZZ-MSG-{len(self.sms)}"

	def _broadcast(self, **kw):
		args = {"title": TITLE, "body": "Seeds.", "recipient_group": "Farmers", "channels": ["sms"], **kw}
		return svc.broadcast(**args)

	def _log(self, name):
		rows = frappe.get_all(job.LOG, filters={"broadcast": name}, fields=["*"])
		return {r.farmer_id: r for r in rows}

	def test_send_is_queued_and_the_job_logs_every_farmer(self):
		out = self._broadcast(woreda=WOREDA)
		self.assertEqual((out["delivery_status"], out["recipients"]), ("Queued", 0))
		self.assertEqual(self.enqueue.call_args.kwargs["broadcast_name"], out["broadcast_id"])
		self.assertEqual(self.sms, [])  # nothing goes out inside the request

		reader = FakeReader(FARMERS)
		job.send_to_farmers(out["broadcast_id"], reader=reader)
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

	def test_a_stopped_job_resumes_without_a_second_sms(self):
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		with self.assertRaises(FarmerRegistryError):
			job.send_to_farmers(name, reader=FakeReader(FARMERS, fail_on="f3", by_record=True))
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Failed")
		self.enqueue.reset_mock()
		job.resume_unfinished()
		self.assertIn(name, [c.kwargs["broadcast_name"] for c in self.enqueue.call_args_list])

		job.send_to_farmers(name, reader=FakeReader(FARMERS))
		job.send_to_farmers(name, reader=FakeReader(FARMERS))  # a finished one does nothing
		self.assertEqual([m["recipient"] for m in self.sms], ["+251911000201", "+251911000203"])
		self.assertEqual(frappe.db.get_value("DA Broadcast", name, "delivery_status"), "Completed")

	def test_a_farmer_of_another_woreda_is_never_sent_to(self):
		"""Even when the registry does not apply the filter."""
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		job.send_to_farmers(
			name, reader=FakeReader([*FARMERS, {"id": "f9", "phone": "+251911000209", "woreda": "Elsewhere"}])
		)
		self.assertNotIn("f9", self._log(name))
		self.assertEqual(len(self.sms), 2)

	def test_no_area_reaches_the_whole_my_farmers_list(self):
		name = self._broadcast()["broadcast_id"]
		reader = FakeReader([*FARMERS, {"id": "f9", "phone": "+251911000209", "woreda": "Elsewhere"}])
		job.send_to_farmers(name, reader=reader)
		self.assertEqual(reader.filters[0], {})
		self.assertEqual(set(self._log(name)), {"f1", "f2", "f3", "f9"})

	def test_an_unknown_area_code_is_refused(self):
		"""Recorded, its area would be empty, and the SMS would go to every farmer."""
		for area in ({"woreda": "ET99-W99"}, {"region": "ET04", "kebele": "ET99-K99"}):
			with self.assertRaises(frappe.ValidationError, msg=area):
				self._broadcast(**area)
		self.enqueue.assert_not_called()
		self.assertEqual(frappe.db.count("DA Broadcast", {"title": TITLE}), 0)

	def test_a_supervisor_reads_only_the_farmers_of_their_own_area(self):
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
			job.send_to_farmers(name, reader=FakeReader(farmers))
			log = self._log(name)
			self.assertEqual(
				{k: (r.region, r.woreda) for k, r in log.items()},
				{"own": ("ET04", WOREDA), "other": ("ET04", "ET04-W02"), "unmatched": ("ET04", None)},
			)
			docs = {k: frappe.get_doc(job.LOG, r.name) for k, r in log.items()}
			with as_user(user):
				rows = frappe.get_list(job.LOG, filters={"broadcast": name}, pluck="farmer_id")
				readable = {k for k, doc in docs.items() if doc.has_permission("read")}
			self.assertEqual((rows, readable), (["own"], {"own"}))
			# No area limit: every farmer, the unmatched one too.
			self.assertEqual(len(frappe.get_list(job.LOG, filters={"broadcast": name})), 3)

	def test_the_list_is_the_senders_own(self):
		"""The area goes through the same User Permission filter as GET /farmers, for the sender."""
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		with patch.object(job.utils, "apply_geo_user_permissions", return_value={}) as scoped:
			job.send_to_farmers(name, reader=FakeReader([]))
		self.assertEqual(scoped.call_args.args[0]["woreda_code"], {"eq": WOREDA})
		self.assertEqual(scoped.call_args.kwargs["user"], "Administrator")

	def test_farmers_are_reached_by_sms_only(self):
		for channels in (None, ["in_app"], ["in_app", "sms"]):
			with self.assertRaises(frappe.ValidationError, msg=channels):
				self._broadcast(woreda=WOREDA, channels=channels)
		self.enqueue.assert_not_called()

	def test_sms_status_is_copied_to_the_log(self):
		name = self._broadcast(woreda=WOREDA)["broadcast_id"]
		job.send_to_farmers(name, reader=FakeReader(FARMERS[:1]))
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
				"event": job.FARMER_SMS,
			}
		).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value(job.LOG, {"broadcast": name, "farmer_id": "f1"}, "oan_message", message.name)
		job.sync_sms_status()
		self.assertEqual(self._log(name)["f1"].status, "Delivered")
