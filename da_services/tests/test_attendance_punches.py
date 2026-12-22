"""DA Attendance Punch: create (one In + one Out per day) + today-latest with next_action + daily list."""

from __future__ import annotations

import io
from unittest.mock import patch

import frappe
from frappe.permissions import add_user_permission
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime, today
from openpyxl import load_workbook

from da_services.api.v1 import attendance_punches as api
from da_services.da_services.doctype.da_attendance_punch.da_attendance_punch import DAAttendancePunch
from da_services.services import attendance_punches as svc
from da_services.services import constants as C
from da_services.tests.fixtures import live_geo, set_username

DA_USER = "atp-da@da.local"
DA2_USER = "atp-da2@da.local"
SUP_USER = "atp-sup@da.local"
DA_ID = "DA-ATP-0001"
DA2_ID = "DA-ATP-0002"
SUP_DA_ID = "DA-ATP-SUP1"
ALL_USERS = (DA_USER, DA2_USER, SUP_USER)


def _user(
	email: str, roles: list[str], *, first_name: str | None = None, last_name: str | None = None
) -> str:
	first = first_name or email.split("@")[0]
	last = last_name or ""
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = first
		u.last_name = last
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	else:
		frappe.db.set_value(
			"User",
			email,
			{
				"first_name": first,
				"last_name": last,
				"full_name": f"{first} {last}".strip(),
			},
			update_modified=False,
		)
	u = frappe.get_doc("User", email)
	for role in roles:
		if role not in frappe.get_roles(email):
			u.add_roles(role)
	return email


def _split_now(when=None) -> tuple[str, str]:
	dt = when or now_datetime()
	stamp = str(dt)
	# "YYYY-MM-DD HH:MM:SS[.ffffff]"
	date_part, time_part = stamp.split(" ", 1)
	if "." in time_part:
		time_part = time_part.split(".", 1)[0]
	return date_part, time_part


class TestAttendancePunches(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.geo = live_geo()

	def setUp(self):
		frappe.set_user("Administrator")
		self._clean()
		_user(DA_USER, [C.ROLE_DA], first_name="Tadesse", last_name="Alemu")
		_user(DA2_USER, [C.ROLE_DA], first_name="Oluma", last_name="Fikadu")
		_user(SUP_USER, [C.ROLE_SUPERVISOR])
		set_username(DA_USER, DA_ID)
		set_username(DA2_USER, DA2_ID)
		set_username(SUP_USER, SUP_DA_ID)

	def tearDown(self):
		frappe.set_user("Administrator")
		self._clean()

	def _clean(self):
		frappe.db.delete("DA Attendance Punch", {"user": ("in", ALL_USERS)})
		frappe.db.delete("User Permission", {"user": ("in", ALL_USERS)})
		for email in ALL_USERS:
			if frappe.db.exists("User", email):
				frappe.db.set_value("User", email, "da_registry_id", None, update_modified=False)
				frappe.db.set_value("User", email, "username", None, update_modified=False)
				frappe.cache.hdel("user_permissions", email)

	def _punch(self, *, action: str = "Punch In", woreda=True, kebele=True, when=None, **over):
		punched_date, punched_time = _split_now(when)
		body = {
			"action": action,
			"punched_date": punched_date,
			"punched_time": punched_time,
			"region": self.geo["region"],
			"zone": self.geo["zone"],
		}
		if woreda:
			body["woreda"] = self.geo["woreda"]
		if kebele:
			body["kebele"] = self.geo["kebele"]
		body.update(over)
		svc.create_punch(**body)
		# Latest for this user/day after insert (tests assert via get_today_latest / get_doc).
		return frappe.get_all(
			"DA Attendance Punch",
			filters={"user": frappe.session.user},
			fields=[
				"name",
				"action",
				"punched_date",
				"punched_time",
				"da_id",
				"region",
				"zone",
				"woreda",
				"kebele",
				"gps_lat",
				"gps_lng",
			],
			order_by="creation desc",
			limit=1,
		)[0]

	def test_today_empty_then_create_and_next_action(self):
		frappe.set_user(DA_USER)
		empty = svc.get_today_latest()
		self.assertEqual(empty["next_action"], "Punch In")
		self.assertIsNone(empty["id"])
		self.assertIsNone(empty["punched_date"])
		self.assertIsNone(empty["punched_time"])

		created = self._punch(lat=9.032, lng=38.7469)
		self.assertEqual(created.action, "Punch In")
		self.assertEqual(created.da_id, DA_ID)
		self.assertEqual(created.region, self.geo["region"])
		self.assertEqual(float(created.gps_lat), 9.032)
		self.assertEqual(float(created.gps_lng), 38.7469)

		latest = svc.get_today_latest()
		self.assertEqual(latest["id"], created.name)
		self.assertEqual(latest["next_action"], "Punch Out")
		self.assertEqual(latest["punched_date"], str(created.punched_date))
		self.assertTrue(latest["punched_time"])

	def test_supervisor_without_kebele_and_optional_geo(self):
		frappe.set_user(SUP_USER)
		created = self._punch(action="Punch In", kebele=False, when=f"{today()} 08:00:00")
		self.assertEqual(created.da_id, SUP_DA_ID)
		self.assertEqual(created.woreda, self.geo["woreda"])
		self.assertFalse(created.kebele)

		# region/zone optional: punch with none
		svc.create_punch(
			action="Punch Out",
			punched_date=today(),
			punched_time="18:00:00",
		)
		row = frappe.get_all(
			"DA Attendance Punch",
			filters={"user": SUP_USER, "action": "Punch Out"},
			fields=["region", "zone", "name"],
			limit=1,
		)[0]
		self.assertFalse(row.region)
		self.assertFalse(row.zone)

	def _punch_at(self, action: str, punched_time: str, punched_date=None):
		svc.create_punch(action=action, punched_date=punched_date or today(), punched_time=punched_time)

	def _count(self, user: str = DA_USER) -> int:
		return frappe.db.count("DA Attendance Punch", {"user": user, "punched_date": today()})

	def test_in_then_out_completes_the_day(self):
		frappe.set_user(DA_USER)
		self._punch_at("Punch In", "09:00:00")
		self.assertEqual(svc.get_today_latest()["next_action"], "Punch Out")

		self._punch_at("Punch Out", "17:00:00")
		latest = svc.get_today_latest()
		self.assertIsNone(latest["next_action"])
		self.assertEqual(latest["punched_time"], "17:00:00")
		self.assertTrue(latest["id"])
		self.assertEqual(self._count(), 2)

	def test_second_punch_in_rejected(self):
		frappe.set_user(DA_USER)
		self._punch_at("Punch In", "09:00:00")
		with self.assertRaisesRegex(frappe.DuplicateEntryError, "already punched in"):
			self._punch_at("Punch In", "10:00:00")
		self.assertEqual(self._count(), 1)

		frappe.local.response = frappe._dict()
		out = api.create(action="Punch In", punched_date=str(today()), punched_time="11:00:00")
		self.assertEqual(frappe.local.response.get("http_status_code"), 409)
		self.assertEqual(out["code"], "DUPLICATE_ENTRY")
		frappe.local.response = frappe._dict()

	def test_second_punch_out_rejected(self):
		frappe.set_user(DA_USER)
		self._punch_at("Punch In", "09:00:00")
		self._punch_at("Punch Out", "17:00:00")
		with self.assertRaisesRegex(frappe.DuplicateEntryError, "already punched out"):
			self._punch_at("Punch Out", "18:00:00")
		self.assertEqual(self._count(), 2)

	def test_punch_out_without_punch_in_rejected(self):
		frappe.set_user(DA_USER)
		with self.assertRaisesRegex(frappe.ValidationError, "Punch In is required"):
			self._punch_at("Punch Out", "17:00:00")
		self.assertEqual(self._count(), 0)

		frappe.local.response = frappe._dict()
		out = api.create(action="Punch Out", punched_date=str(today()), punched_time="17:00:00")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)
		self.assertEqual(out["code"], "VALIDATION_ERROR")
		frappe.local.response = frappe._dict()

	def test_punch_out_earlier_than_punch_in_rejected(self):
		frappe.set_user(DA_USER)
		self._punch_at("Punch In", "09:00:00")
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be earlier"):
			self._punch_at("Punch Out", "08:59:59")
		self.assertEqual(self._count(), 1)

	def test_other_user_and_other_day_unaffected(self):
		frappe.set_user(DA_USER)
		self._punch_at("Punch In", "09:00:00")
		self._punch_at("Punch In", "09:00:00", punched_date=add_days(today(), -1))

		frappe.set_user(DA2_USER)
		self._punch_at("Punch In", "09:00:00")
		self.assertEqual(self._count(DA2_USER), 1)
		self.assertEqual(self._count(DA_USER), 1)

	def test_concurrent_duplicate_hits_unique_index(self):
		frappe.set_user(DA_USER)
		self._punch_at("Punch In", "09:00:00")
		# Simulates a double tap where both requests pass validate before either inserts.
		with patch.object(DAAttendancePunch, "validate_one_punch_per_day"):
			with self.assertRaisesRegex(frappe.DuplicateEntryError, "already punched in"):
				self._punch_at("Punch In", "09:00:01")
		self.assertFalse(any("unique" in str(m) for m in frappe.local.message_log))
		self.assertEqual(self._count(), 1)

	def test_yesterday_punch_not_in_today_latest(self):
		frappe.set_user(DA_USER)
		yesterday = f"{add_days(today(), -1)} 18:00:00"
		self._punch(action="Punch In", when=yesterday)
		empty = svc.get_today_latest()
		self.assertEqual(empty["next_action"], "Punch In")
		self.assertIsNone(empty["id"])

		today_row = self._punch(action="Punch In")
		latest = svc.get_today_latest()
		self.assertEqual(latest["id"], today_row.name)

	def test_missing_username_rejected(self):
		frappe.set_user(DA_USER)
		frappe.db.set_value("User", DA_USER, "username", None, update_modified=False)
		with self.assertRaises(frappe.MandatoryError):
			self._punch()

	def test_missing_punched_date_rejected(self):
		frappe.set_user(DA_USER)
		with self.assertRaises(frappe.MandatoryError):
			svc.create_punch(
				action="Punch In",
				punched_date=None,
				punched_time="09:00:00",
			)

	def test_list_in_and_out_hours_and_names(self):
		frappe.set_user(DA_USER)
		day = today()
		svc.create_punch(
			action="Punch In",
			punched_date=day,
			punched_time="09:00:00",
			region=self.geo["region"],
			zone=self.geo["zone"],
			woreda=self.geo["woreda"],
			kebele=self.geo["kebele"],
		)
		svc.create_punch(
			action="Punch Out",
			punched_date=day,
			punched_time="13:27:00",
			region=self.geo["region"],
			zone=self.geo["zone"],
			woreda=self.geo["woreda"],
			kebele=self.geo["kebele"],
		)
		rows, total = svc.list_attendance(from_date=day, to_date=day, user=DA_USER)
		self.assertEqual(total, 1)
		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual(row["user"], DA_USER)
		self.assertEqual(row["user_name"], "Tadesse Alemu")
		self.assertEqual(row["da_id"], DA_ID)
		self.assertEqual(row["kebele"], self.geo["kebele"])
		self.assertNotIn("kebele_name", row)
		self.assertEqual(row["punched_date"], str(day))
		self.assertEqual(row["status"], "Checked In")
		self.assertEqual(row["check_in"], "09:00:00")
		self.assertEqual(row["check_out"], "13:27:00")
		self.assertEqual(row["hours_logged"], "4h 27m")

	def test_list_in_only_null_hours(self):
		frappe.set_user(DA_USER)
		day = today()
		svc.create_punch(
			action="Punch In",
			punched_date=day,
			punched_time="08:51:00",
			kebele=self.geo["kebele"],
		)
		rows, total = svc.list_attendance(from_date=day, to_date=day, user=DA_USER)
		self.assertEqual(total, 1)
		row = rows[0]
		self.assertEqual(row["status"], "Checked In")
		self.assertEqual(row["check_in"], "08:51:00")
		self.assertIsNone(row["check_out"])
		self.assertIsNone(row["hours_logged"])

	def test_list_date_filter_excludes_other_days(self):
		frappe.set_user(DA_USER)
		yesterday = add_days(today(), -1)
		day = today()
		svc.create_punch(
			action="Punch In",
			punched_date=yesterday,
			punched_time="10:00:00",
			kebele=self.geo["kebele"],
		)
		svc.create_punch(
			action="Punch In",
			punched_date=day,
			punched_time="11:00:00",
			kebele=self.geo["kebele"],
		)
		rows, total = svc.list_attendance(from_date=day, to_date=day, user=DA_USER)
		self.assertEqual(total, 1)
		self.assertEqual(rows[0]["punched_date"], str(day))
		self.assertEqual(rows[0]["check_in"], "11:00:00")

	def test_list_out_of_grant_kebele_filter_empty(self):
		# User Permission on primary kebele; filter to foreign kebele → empty page (not 403).
		if not self.geo.get("foreign_kebele"):
			self.skipTest("no foreign_kebele on this site")
		frappe.set_user("Administrator")
		add_user_permission("DA Kebele", self.geo["kebele"], DA_USER, ignore_permissions=True)
		frappe.cache.hdel("user_permissions", DA_USER)

		frappe.set_user(DA_USER)
		day = today()
		svc.create_punch(
			action="Punch In",
			punched_date=day,
			punched_time="09:00:00",
			region=self.geo["region"],
			zone=self.geo["zone"],
			woreda=self.geo["woreda"],
			kebele=self.geo["kebele"],
		)
		rows, total = svc.list_attendance(
			user=DA_USER, from_date=day, to_date=day, kebele=self.geo["foreign_kebele"]
		)
		self.assertEqual(total, 0)
		self.assertEqual(rows, [])

	def test_list_user_required(self):
		frappe.set_user(DA_USER)
		with self.assertRaises(frappe.ValidationError):
			svc.list_attendance(user="")
		with self.assertRaises(frappe.ValidationError):
			svc.list_attendance(user="   ")

	def test_list_filters_kebele_woreda_and_date_range(self):
		frappe.set_user(DA_USER)
		day = today()
		yesterday = add_days(day, -1)
		geo = dict(
			region=self.geo["region"],
			zone=self.geo["zone"],
			woreda=self.geo["woreda"],
			kebele=self.geo["kebele"],
		)
		svc.create_punch(action="Punch In", punched_date=yesterday, punched_time="09:00:00", **geo)
		svc.create_punch(action="Punch In", punched_date=day, punched_time="10:00:00", **geo)

		by_kebele, n = svc.list_attendance(
			user=DA_USER, from_date=day, to_date=day, kebele=self.geo["kebele"]
		)
		self.assertEqual(n, 1)
		self.assertEqual(by_kebele[0]["kebele"], self.geo["kebele"])
		self.assertEqual(by_kebele[0]["check_in"], "10:00:00")

		by_range, n = svc.list_attendance(user=DA_USER, from_date=yesterday, to_date=day)
		self.assertEqual(n, 2)
		self.assertEqual({r["punched_date"] for r in by_range}, {str(yesterday), str(day)})

		by_woreda, n = svc.list_attendance(
			user=DA_USER, from_date=day, to_date=day, woreda=self.geo["woreda"]
		)
		self.assertEqual(n, 1)
		self.assertEqual(by_woreda[0]["da_id"], DA_ID)

		# Other user's punches are not mixed in when user is required.
		frappe.set_user(DA2_USER)
		svc.create_punch(action="Punch In", punched_date=day, punched_time="11:00:00", **geo)
		frappe.set_user("Administrator")
		only_da, n = svc.list_attendance(user=DA_USER, from_date=day, to_date=day)
		self.assertEqual(n, 1)
		self.assertEqual(only_da[0]["user"], DA_USER)

	def test_list_incomplete_date_range_rejected(self):
		frappe.set_user(DA_USER)
		with self.assertRaises(frappe.ValidationError):
			svc.list_attendance(user=DA_USER, from_date=today())
		with self.assertRaises(frappe.ValidationError):
			svc.list_attendance(user=DA_USER, to_date=today())

	def test_export_workbook_matches_list_row(self):
		frappe.set_user(DA_USER)
		day = today()
		geo = dict(
			region=self.geo["region"],
			zone=self.geo["zone"],
			woreda=self.geo["woreda"],
			kebele=self.geo["kebele"],
		)
		svc.create_punch(action="Punch In", punched_date=day, punched_time="09:00:00", **geo)
		svc.create_punch(action="Punch Out", punched_date=day, punched_time="13:27:00", **geo)

		filename, content = svc.export_attendance(user=DA_USER, from_date=day, to_date=day)
		self.assertEqual(filename, f"attendance-{day}-to-{day}.xlsx")
		workbook = load_workbook(filename=io.BytesIO(content))
		self.assertEqual(workbook.sheetnames, [svc.EXPORT_SHEET])
		rows = list(workbook[svc.EXPORT_SHEET].iter_rows(values_only=True))
		self.assertEqual(rows[0], tuple(label for _key, label in svc.EXPORT_COLUMNS))
		self.assertEqual(
			rows[1],
			(
				DA_USER,
				"Tadesse Alemu",
				DA_ID,
				self.geo["kebele"],
				str(day),
				"Checked In",
				"09:00:00",
				"13:27:00",
				"4h 27m",
			),
		)
		self.assertEqual(len(rows), 2)

	def test_export_respects_filters_and_empty_is_headers_only(self):
		frappe.set_user(DA_USER)
		day = today()
		yesterday = add_days(day, -1)
		svc.create_punch(
			action="Punch In", punched_date=yesterday, punched_time="09:00:00", kebele=self.geo["kebele"]
		)
		svc.create_punch(
			action="Punch In", punched_date=day, punched_time="10:00:00", kebele=self.geo["kebele"]
		)

		# Date filter excludes yesterday; both days together export unpaginated.
		_filename, content = svc.export_attendance(user=DA_USER, from_date=day, to_date=day)
		sheet = load_workbook(filename=io.BytesIO(content))[svc.EXPORT_SHEET]
		self.assertEqual(sheet.max_row, 2)
		self.assertEqual(sheet.cell(row=2, column=5).value, str(day))

		_filename, content = svc.export_attendance(user=DA_USER, from_date=yesterday, to_date=day)
		sheet = load_workbook(filename=io.BytesIO(content))[svc.EXPORT_SHEET]
		self.assertEqual(sheet.max_row, 3)

		empty_day = add_days(day, -30)
		_filename, content = svc.export_attendance(user=DA_USER, from_date=empty_day, to_date=empty_day)
		sheet = load_workbook(filename=io.BytesIO(content))[svc.EXPORT_SHEET]
		self.assertEqual(sheet.max_row, 1)
		self.assertEqual(sheet.cell(row=1, column=1).value, "User")

	def test_export_route_download_and_unsupported_format(self):
		frappe.set_user(DA_USER)
		day = today()
		svc.create_punch(
			action="Punch In", punched_date=day, punched_time="09:00:00", kebele=self.geo["kebele"]
		)
		frappe.response.clear()
		try:
			api.list_attendance(user=DA_USER, from_date=str(day), to_date=str(day), export="xlsx")
			self.assertEqual(frappe.response.get("type"), "download")
			self.assertEqual(frappe.response.get("filename"), f"attendance-{day}-to-{day}.xlsx")
			self.assertEqual(frappe.response.get("content_type"), api.XLSX_MIME)
			self.assertTrue(frappe.response.get("filecontent"))
		finally:
			frappe.response.clear()

		out = api.list_attendance(user=DA_USER, export="pdf")
		self.assertEqual(out["status"], "error")
		self.assertEqual(frappe.response.get("http_status_code"), 400)
		frappe.response.pop("http_status_code", None)
