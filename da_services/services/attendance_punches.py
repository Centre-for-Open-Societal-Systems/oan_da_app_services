"""DA Attendance Punch: one row per punch-in or punch-out.

GET today returns next_action for the FE button. POST stores the event only.
GET list returns one attendance row per punched_date for a required ``user``.
GET list with ``export=xlsx`` returns those same daily rows (all of them) as a workbook.
Role DocPerm + Link/reqd meta own access and field rules. The DocType controller enforces one
Punch In and one Punch Out per user and punched_date; next_action is null once both exist.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import date

import frappe
from frappe import _
from frappe.utils import get_time, getdate
from frappe.utils.xlsxutils import make_xlsx

DOCTYPE = "DA Attendance Punch"
LIST_FIELDS = [
	"name",
	"user",
	"da_id",
	"action",
	"punched_date",
	"punched_time",
	"kebele",
]
EXPORT_SHEET = "Attendance"
EXPORT_COLUMNS = (
	("user", "User"),
	("user_name", "User Name"),
	("da_id", "DA ID"),
	("kebele", "Kebele"),
	("punched_date", "Punched Date"),
	("status", "Status"),
	("check_in", "Check-in"),
	("check_out", "Check-out"),
	("hours_logged", "Hours Logged"),
)


def get_today_latest() -> dict:
	"""Today's latest punch for the session user, plus next_action for the FE button
	(Punch In → Punch Out → None once the day is complete)."""
	rows = frappe.get_list(
		DOCTYPE,
		filters={"user": frappe.session.user, "punched_date": getdate()},
		fields=["name", "action", "punched_date", "punched_time"],
		order_by="punched_date desc, punched_time desc, creation desc",
		limit=1,
	)
	if not rows:
		return {
			"next_action": "Punch In",
			"id": None,
			"punched_date": None,
			"punched_time": None,
		}
	row = rows[0]
	punched_time = None
	if row.get("punched_time") not in (None, ""):
		punched_time = get_time(row.punched_time).strftime("%H:%M:%S")
	return {
		"next_action": "Punch Out" if row.get("action") == "Punch In" else None,
		"id": row.get("name"),
		"punched_date": str(getdate(row.punched_date)) if row.get("punched_date") else None,
		"punched_time": punched_time,
	}


def _daily_rows(
	*,
	user: str,
	from_date=None,
	to_date=None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
) -> tuple[list[dict], date, date]:
	"""All daily attendance rows for one user, plus the resolved date range.

	``user`` is required from the FE. Date range uses ``from_date`` + ``to_date``
	(defaults to site today when both omitted). Other query args only narrow get_list.
	Scoped by Role DocPerm + User Permissions via ``get_list``.
	"""
	user = user.strip()
	if not user:
		frappe.throw(_("user is required."), frappe.ValidationError)

	filters: dict = {"user": user}
	if from_date and to_date:
		start_day, end_day = getdate(from_date), getdate(to_date)
		filters["punched_date"] = ("between", [start_day, end_day])
	elif from_date or to_date:
		frappe.throw(_("from_date and to_date are both required for a date range."), frappe.ValidationError)
	else:
		start_day = end_day = getdate()
		filters["punched_date"] = start_day

	for field, value in (
		("da_id", da_id),
		("region", region),
		("zone", zone),
		("woreda", woreda),
		("kebele", kebele),
	):
		value = (value or "").strip()
		if value:
			filters[field] = value

	punches = frappe.get_list(
		DOCTYPE,
		filters=filters,
		fields=LIST_FIELDS,
		order_by="punched_date asc, punched_time asc, creation asc",
		limit_page_length=0,
	)

	# Asc order → first Punch In / last Punch Out per day.
	by_day: OrderedDict[str, dict] = OrderedDict()
	for punch in punches:
		day = punch.get("punched_date")
		if not day:
			continue
		day = str(getdate(day))
		row = by_day.get(day)
		if row is None:
			row = {
				"user": punch.get("user"),
				"da_id": punch.get("da_id"),
				"kebele": punch.get("kebele") or None,
				"punched_date": day,
				"check_in": None,
				"check_out": None,
			}
			by_day[day] = row
		else:
			row["da_id"] = row["da_id"] or punch.get("da_id")
			row["kebele"] = row["kebele"] or punch.get("kebele") or None

		if punch.get("action") == "Punch In" and row["check_in"] is None:
			row["check_in"] = punch.get("punched_time")
			row["kebele"] = punch.get("kebele") or row["kebele"]
		elif punch.get("action") == "Punch Out":
			row["check_out"] = punch.get("punched_time")

	user_name = frappe.db.get_value("User", user, "full_name")

	rows = []
	for r in by_day.values():
		check_in = get_time(r["check_in"]) if r["check_in"] not in (None, "") else None
		check_out = get_time(r["check_out"]) if r["check_out"] not in (None, "") else None
		hours = None
		if check_in and check_out:
			secs = (
				check_out.hour * 3600
				+ check_out.minute * 60
				+ check_out.second
				- check_in.hour * 3600
				- check_in.minute * 60
				- check_in.second
			)
			if secs >= 0:
				hours = f"{secs // 3600}h {(secs % 3600) // 60}m"
		rows.append(
			{
				"user": r["user"],
				"user_name": user_name,
				"da_id": r["da_id"],
				"kebele": r["kebele"],
				"punched_date": r["punched_date"],
				"status": "Checked In" if check_in else None,
				"check_in": check_in.strftime("%H:%M:%S") if check_in else None,
				"check_out": check_out.strftime("%H:%M:%S") if check_out else None,
				"hours_logged": hours,
			}
		)

	return rows, start_day, end_day


def list_attendance(
	*,
	user: str,
	from_date=None,
	to_date=None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
	limit: int = 50,
	start: int = 0,
) -> tuple[list[dict], int]:
	"""One page of the daily attendance rows for one user (see ``_daily_rows``)."""
	rows, _start_day, _end_day = _daily_rows(
		user=user,
		from_date=from_date,
		to_date=to_date,
		da_id=da_id,
		region=region,
		zone=zone,
		woreda=woreda,
		kebele=kebele,
	)
	limit = max(1, min(int(limit), 500))
	start = max(0, int(start))
	page = rows[start : start + limit]
	return page, len(page)


def export_attendance(
	*,
	user: str,
	from_date=None,
	to_date=None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
) -> tuple[str, bytes]:
	"""``(filename, xlsx_bytes)`` of all daily rows for the same filters as the list.

	No pagination: every filtered day is in the sheet. Columns mirror the list
	response (see ``EXPORT_COLUMNS``); an empty result is a headers-only workbook.
	"""
	rows, start_day, end_day = _daily_rows(
		user=user,
		from_date=from_date,
		to_date=to_date,
		da_id=da_id,
		region=region,
		zone=zone,
		woreda=woreda,
		kebele=kebele,
	)
	sheet_rows = [[label for _key, label in EXPORT_COLUMNS]]
	for row in rows:
		sheet_rows.append([row.get(key) or "" for key, _label in EXPORT_COLUMNS])
	content = make_xlsx(sheet_rows, EXPORT_SHEET).getvalue()
	return f"attendance-{start_day}-to-{end_day}.xlsx", content


def create_punch(
	*,
	action: str,
	punched_date=None,
	punched_time=None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
	lat=None,
	lng=None,
) -> None:
	"""Insert one punch for the session user. FE supplies date, time, optional geo and GPS."""
	payload = {
		"doctype": DOCTYPE,
		"user": frappe.session.user,
		"action": (action or "").strip() or None,
		"punched_date": getdate(punched_date) if punched_date not in (None, "") else None,
		"punched_time": punched_time if punched_time not in (None, "") else None,
		"region": (region or "").strip() or None,
		"zone": (zone or "").strip() or None,
		"woreda": (woreda or "").strip() or None,
		"kebele": (kebele or "").strip() or None,
	}
	# Only set GPS when FE sent coordinates (Float defaults to 0.0 otherwise).
	if lat not in (None, ""):
		payload["gps_lat"] = float(lat)
	if lng not in (None, ""):
		payload["gps_lng"] = float(lng)
	frappe.get_doc(payload).insert()
