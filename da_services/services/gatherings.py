"""DA Gathering use-cases: plan, list, get, cancel.

Visibility and create/write access are Frappe DocType Role permissions + User
Permissions only. Service holds product rules Frappe cannot express (SMS log
rows, invitee snapshot validation) plus thin response shaping.

Invitee kebele membership is not re-checked here — FE picks from the scoped
farmer list; ``farmer_id`` / ``farmer_name`` / ``phone`` are required from FE
(no DA Farmer Reference lookup).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import format_time, get_time, getdate, now_datetime
from oan_messaging_service.api import queue_sms
from oan_messaging_service.sms import clean_mobile

from da_services.da_services.doctype.da_gathering.da_gathering import CANCELLED, COMPLETED, PLANNED
from da_services.services import geo
from da_services.services.utils import is_schedule_past, user_full_names

FIELDS = [
	"name",
	"user",
	"da_id",
	"title",
	"purpose",
	"scheduled_date",
	"scheduled_time",
	"status",
	"location_name",
	"address",
	"landmark",
	"location_lat",
	"location_lng",
	"notify_farmers_sms",
	"assigned_by",
	"region",
	"zone",
	"woreda",
	"kebele",
	"completed_at",
	"cancel_reason",
	"cancelled_at",
	"client_op_id",
	"modified",
]
DATETIME_FIELDS = ("scheduled_date", "completed_at", "cancelled_at", "modified")
VISIT_TYPE = "Gathering"


def _planner_fields(row) -> dict:
	"""Visit-shaped keys, so the Visit Planner shows a gathering next to the visits.

	Same rule as a visit: a Planned row whose date and time have passed is overdue.
	"""
	status = row.get("status")
	scheduled_date = row.get("scheduled_date")
	if status == COMPLETED:
		planner_status = "completed"
	elif status == PLANNED and scheduled_date and is_schedule_past(scheduled_date, row.get("scheduled_time")):
		planner_status = "overdue"
	else:
		planner_status = "scheduled"
	return {
		"visit_type": VISIT_TYPE,
		"physical_status": status,
		"ui_status": status,
		"planner_status": planner_status,
	}


def _nested_location(row) -> dict:
	"""API location object from flat DocType / get_list fields."""
	return {
		"name": row.get("location_name"),
		"address": row.get("address"),
		"landmark": row.get("landmark"),
		"lat": row.get("location_lat"),
		"lng": row.get("location_lng"),
		"region": row.get("region"),
		"zone": row.get("zone"),
		"woreda": row.get("woreda"),
		"kebele": row.get("kebele"),
	}


def serialize(gathering: Document) -> dict:
	"""API response shape (nested location + children). Not a Frappe concern."""
	payload = {field_name: gathering.get(field_name) for field_name in FIELDS}
	payload.update(_planner_fields(payload))
	for field_name in DATETIME_FIELDS:
		value = payload.get(field_name)
		if value is not None and hasattr(value, "isoformat"):
			payload[field_name] = value.isoformat()
	if payload.get("scheduled_time"):
		payload["scheduled_time"] = get_time(payload["scheduled_time"]).strftime("%H:%M:%S")
	creation = gathering.get("creation")
	payload["creation"] = (
		creation.isoformat() if creation is not None and hasattr(creation, "isoformat") else creation
	)
	payload["created_by_user"] = gathering.get("created_by_user")
	payload["modified_by"] = gathering.get("modified_by")
	payload["location"] = _nested_location(gathering)
	payload["attendees"] = [
		{
			"farmer_id": attendee.farmer_id,
			"farmer_name": attendee.farmer_name,
			"phone": attendee.phone,
			"sms_status": attendee.sms_status,
		}
		for attendee in (gathering.get("attendees") or [])
	]
	payload["sms_logs"] = [
		{
			"farmer_id": sms_log.farmer_id,
			"phone": sms_log.phone,
			"status": sms_log.status,
			"message_body": sms_log.message_body,
			"provider_ref": sms_log.provider_ref,
			"error": sms_log.error,
			"queued_at": sms_log.queued_at.isoformat() if sms_log.queued_at else None,
			"sent_at": sms_log.sent_at.isoformat() if sms_log.sent_at else None,
		}
		for sms_log in (gathering.get("sms_logs") or [])
	]
	payload["farmer_ids"] = [attendee["farmer_id"] for attendee in payload["attendees"]]
	return payload


def _gathering_sms_text(gathering: Document) -> str:
	"""Short invite SMS; omit Venue / Coordinates when those values are missing."""
	schedule_date = getdate(gathering.scheduled_date) if gathering.scheduled_date else ""
	schedule_time = format_time(gathering.scheduled_time, "HH:mm")
	da_name = user_full_names({gathering.user}).get(gathering.user) or gathering.user or "DA"
	parts = [
		f"Dear Farmer, you are invited to a gathering organized by {da_name}"
		f" on {schedule_date} at {schedule_time}."
	]
	venue = (gathering.location_name or "").strip() or (gathering.address or "").strip()
	if venue:
		parts.append(f" Venue: {venue}.")
	lat, lng = gathering.location_lat, gathering.location_lng
	if lat is not None and lng is not None and str(lat).strip() != "" and str(lng).strip() != "":
		parts.append(f" Coordinates: {lat}, {lng}.")
	return "".join(parts)


def _queue_gathering_sms(gathering: Document) -> None:
	"""Hand each SMS log to messaging outbox. ``queue_sms`` never raises; delivery is messaging's job.

	Only attendees with a valid mobile get an SMS log row (see ``plan_gathering``).
	"""
	attendee_by_farmer = {row.farmer_id: row for row in (gathering.attendees or [])}
	for sms_log in gathering.sms_logs or []:
		attendee = attendee_by_farmer.get(sms_log.farmer_id)
		message = queue_sms(
			recipient=sms_log.phone,
			text=sms_log.message_body or _gathering_sms_text(gathering),
			purpose="transactional",
			source_reference=sms_log.name,
			reference_doctype="DA Gathering",
			reference_name=gathering.name,
			event="gathering.planned.sms",
		)
		if message:
			sms_log.provider_ref = message
			# Stay Queued: handed to messaging outbox; gateway send is async there.
			sms_log.status = "Queued"
			sms_log.error = None
			if attendee:
				attendee.sms_status = "Queued"
		else:
			sms_log.status = "Skipped"
			sms_log.error = "SMS not queued"
			if attendee:
				attendee.sms_status = "Skipped"
	gathering.save()


def _normalize_farmers(farmers) -> list[dict]:
	"""Require FE ``farmers[]`` with farmer_id, farmer_name; phone optional (no cache lookup)."""
	if not isinstance(farmers, (list, tuple)):
		frappe.throw(_("farmers must be a list."), frappe.ValidationError)
	normalized: list[dict] = []
	seen_farmer_ids: set[str] = set()
	for index, raw in enumerate(farmers):
		if not isinstance(raw, dict):
			frappe.throw(
				_("farmers[{0}] must be an object.").format(index),
				frappe.ValidationError,
			)
		farmer_id = (raw.get("farmer_id") or "").strip()
		farmer_name = (raw.get("farmer_name") or "").strip()
		phone = (raw.get("phone") or "").strip()
		if not farmer_id:
			frappe.throw(_("farmers[{0}].farmer_id is required.").format(index), frappe.ValidationError)
		if not farmer_name:
			frappe.throw(_("farmers[{0}].farmer_name is required.").format(index), frappe.ValidationError)
		if farmer_id in seen_farmer_ids:
			frappe.throw(_("Duplicate farmer_id {0}.").format(farmer_id), frappe.ValidationError)
		seen_farmer_ids.add(farmer_id)
		normalized.append({"farmer_id": farmer_id, "farmer_name": farmer_name, "phone": phone})
	return normalized


def plan_gathering(
	*,
	title: str,
	scheduled_date,
	scheduled_time,
	farmers,
	user: str,
	location: dict | None = None,
	purpose: str | None = None,
	notify_farmers_sms: bool,
	da_id: str | None = None,
	client_op_id: str | None = None,
) -> dict:
	"""Plan a gathering.

	Location client inputs: venue (``location.name``), landmark, lat, lng only.
	Address + region/zone/woreda/kebele are stamped from the DA's Effective Kebele Assignment.
	``farmers`` must include ``farmer_id`` and ``farmer_name`` from the FE; ``phone`` is optional
	and farmers without a valid mobile get no SMS (attendee ``Skipped``, no SMS log row).
	``da_id`` body field is legacy/envelope only; row uses ``User.username``.
	``notify_farmers_sms`` must be an explicit bool from the API (no silent default).
	"""
	user = (user or "").strip()
	if not user:
		frappe.throw(_("user is required."), frappe.ValidationError)
	title = (title or "").strip()
	location = location or {}
	invitees = _normalize_farmers(farmers)

	if client_op_id:
		existing_name = frappe.db.get_value("DA Gathering", {"client_op_id": client_op_id}, "name")
		if existing_name:
			return serialize(frappe.get_doc("DA Gathering", existing_name))

	user_da_id = frappe.db.get_value("User", user, "username")
	if not user_da_id:
		frappe.throw(_("user has no username (DA-ID)."), frappe.ValidationError)

	session_user = frappe.session.user
	gathering = frappe.get_doc(
		{
			"doctype": "DA Gathering",
			"user": user,
			"da_id": user_da_id,
			"title": title,
			"purpose": (purpose or "").strip() or None,
			"scheduled_date": scheduled_date,
			"scheduled_time": scheduled_time,
			"status": PLANNED,
			"location_name": (location.get("name") or location.get("location_name") or "").strip(),
			"landmark": (location.get("landmark") or "").strip() or None,
			"location_lat": location.get("lat"),
			"location_lng": location.get("lng"),
			"notify_farmers_sms": 1 if notify_farmers_sms else 0,
			"assigned_by": session_user if session_user and session_user not in (user, "Guest") else None,
			"client_op_id": client_op_id,
		}
	)
	# Needed before insert so SMS text includes composed address; before_validate stamps again.
	gathering.stamp_scope_and_address()

	for invitee in invitees:
		gathering.append(
			"attendees",
			{
				"farmer_id": invitee["farmer_id"],
				"farmer_name": invitee["farmer_name"],
				"phone": invitee["phone"],
				"sms_status": "Pending",
			},
		)

	if notify_farmers_sms:
		sms_message = _gathering_sms_text(gathering)
		queued_at = now_datetime()
		for attendee in gathering.attendees:
			if not attendee.phone or not clean_mobile(attendee.phone):
				attendee.sms_status = "Skipped"
				continue
			attendee.sms_status = "Queued"
			gathering.append(
				"sms_logs",
				{
					"farmer_id": attendee.farmer_id,
					"phone": attendee.phone,
					"status": "Queued",
					"message_body": sms_message,
					"queued_at": queued_at,
				},
			)

	gathering.insert()

	if notify_farmers_sms:
		# Messaging owns outbox + after-commit dispatch; no DA delivery job.
		_queue_gathering_sms(gathering)

	return serialize(gathering)


def get_gathering(name: str) -> dict:
	return serialize(frappe.get_doc("DA Gathering", name))


def complete_gathering(name: str) -> dict:
	gathering = frappe.get_doc("DA Gathering", name)
	gathering.complete_gathering()
	return serialize(gathering)


def cancel_gathering(name: str, *, reason: str | None = None) -> dict:
	gathering = frappe.get_doc("DA Gathering", name)
	gathering.cancel_gathering(reason)
	return serialize(gathering)


def today_items(date=None) -> list[dict]:
	"""Gathering rows for Today's Plan (merged with visits/tasks in the dashboard service).

	Visibility is Role DocPerm + User Permissions via ``get_list``. Includes Planned,
	Completed, and Cancelled.
	"""
	d = getdate(date) if date else getdate()
	rows = frappe.get_list(
		"DA Gathering",
		filters={"scheduled_date": d},
		fields=[
			"name",
			"title",
			"purpose",
			"scheduled_date",
			"scheduled_time",
			"status",
			"location_name",
			"kebele",
		],
		order_by="scheduled_date asc, scheduled_time asc",
		limit=500,
	)
	kebele_names = geo.display_names("DA Kebele", {r.kebele for r in rows})
	items = []
	for r in rows:
		planner = _planner_fields(r)
		if r.status == COMPLETED:
			status = "Done"
		elif r.status == CANCELLED:
			status = "Cancelled"
		elif planner["planner_status"] == "overdue":
			status = "Overdue"
		else:
			status = "Upcoming"
		subtitle = r.purpose or r.location_name or kebele_names.get(r.kebele) or r.kebele
		items.append(
			{
				"kind": "gathering",
				"id": r.name,
				"time": get_time(r.scheduled_time).strftime("%H:%M") if r.scheduled_time else None,
				"title": r.title or "Gathering",
				"subtitle": subtitle,
				"status": status,
				"href": f"/gatherings/{r.name}",
			}
		)
	return items


def list_gatherings(
	*,
	from_date=None,
	to_date=None,
	date=None,
	status: str | None = None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
	limit: int = 50,
	start: int = 0,
) -> tuple[list[dict], int]:
	"""Gatherings visible via Role DocPerm + User Permissions. Optional filters narrow that set."""
	filters: dict = {}
	if date:
		filters["scheduled_date"] = getdate(date)
	elif from_date and to_date:
		filters["scheduled_date"] = ("between", [getdate(from_date), getdate(to_date)])
	if da_id:
		filters["da_id"] = da_id
	if region:
		filters["region"] = region
	if zone:
		filters["zone"] = zone
	if woreda:
		filters["woreda"] = woreda
	if kebele:
		filters["kebele"] = kebele
	if status:
		filters["status"] = status

	limit = max(1, min(int(limit), 500))
	start = max(0, int(start))
	rows = frappe.get_list(
		"DA Gathering",
		filters=filters,
		fields=FIELDS,
		order_by="scheduled_date asc, scheduled_time asc",
		limit=limit,
		limit_start=start,
	)
	for row in rows:
		row.update(_planner_fields(row))
		for field_name in DATETIME_FIELDS:
			value = row.get(field_name)
			if value is not None and hasattr(value, "isoformat"):
				row[field_name] = value.isoformat()
		if row.get("scheduled_time"):
			row["scheduled_time"] = get_time(row["scheduled_time"]).strftime("%H:%M:%S")
		row["location"] = _nested_location(row)
	return rows, len(rows)
