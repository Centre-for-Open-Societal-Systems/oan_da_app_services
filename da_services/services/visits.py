"""DA Visit use-cases behind the dashboard, planner and outcome form (data-model 5.3).

Visibility and create/write access are Frappe DocType Role permissions + User
Permissions only (no custom Visit permission hooks). These services apply request
filters and product rules only.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, time, timedelta
from io import BytesIO

import frappe
from frappe import _
from frappe.utils import cint, format_time, get_datetime, get_time, getdate, now_datetime, nowdate
from oan_messaging_service.api import queue_sms
from oan_messaging_service.sms import clean_mobile
from PIL import Image
from pypdf import PdfReader

from da_services.da_services.doctype.da_visit.da_visit import (
	CANCELLED,
	COMPLETE,
	IN_PROGRESS,
	MISSED,
	OPEN_STATES,
	PLANNED,
	PLANNED_STATES,
	SUPERSEDED,
)
from da_services.services import constants as C
from da_services.services import geo, storage
from da_services.services import visit_specializations as spec_svc
from da_services.services.notifications import notify_da
from da_services.services.utils import (
	GEO_FILTER_DOCTYPES,
	STORAGE_SETTINGS_DOCTYPE,
	apply_geo_user_permissions,
	is_schedule_past,
	user_full_names,
)
from da_services.utils.parsers import require_bool, require_text

# Hourly Planned → Missed sweep: bound work per scheduler tick.
_MISSED_JOB_BATCH = 100

# Keep in sync with da_services.api.router.PREFIX (avoid importing the API layer here).
_API_PREFIX = "/api/v1/da-services"

# Max farmers in one POST /visits list payload (batch plan).
MAX_BATCH_VISITS = 5

FIELDS = [
	"name",
	"da_id",
	"farmer_id",
	"farmer_name",
	"visit_type",
	"physical_status",
	"purpose",
	"scheduled_date",
	"scheduled_time",
	"duration_min",
	"priority",
	"priority_reason",
	"source",
	"notify_farmer_sms",
	"farmer_mobile",
	"farmer_confirmation",
	"confirmation_note",
	"plot_ref",
	"plot_name",
	"location_lat",
	"location_lng",
	"is_reschedule",
	"rescheduled_from",
	"is_missed",
	"arrived_at",
	"started_at",
	"completed_at",
	"outcome",
	"next_action_type",
	"next_action_date",
	"next_action_time",
	"follow_up_task",
	"follow_up_visit",
	"region",
	"zone",
	"woreda",
	"kebele",
	"client_op_id",
	"modified",
]
_DT = ("scheduled_date", "arrived_at", "started_at", "completed_at", "modified")


def _time_text(value) -> str | None:
	"""A Time field as ``HH:MM:SS`` (the DB returns timedelta on MariaDB, time on Postgres)."""
	return get_time(value).strftime("%H:%M:%S") if value else None


def is_missed_row(status, is_missed=0) -> bool:
	"""Missed KPI: current Missed status or a superseded visit stamped ``is_missed``."""
	return status == MISSED or bool(cint(is_missed))


def _derived(row: dict) -> dict:
	status = row.get("physical_status")
	if status == COMPLETE:
		ui, planner = "Completed", "completed"
	elif status == MISSED:
		ui, planner = MISSED, "scheduled"
	elif status in OPEN_STATES:
		ui = "Confirmed" if row.get("farmer_confirmation") == "Confirmed" else "Planned"
		planner = "scheduled"
	else:
		ui, planner = status, "scheduled"
	return {"ui_status": ui, "planner_status": planner}


def _coordinates(lat, lng) -> dict:
	"""Frappe stores a missing Float as 0, so (0, 0) means no coordinates."""
	if not lat and not lng:
		return {"latitude": None, "longitude": None}
	return {"latitude": lat, "longitude": lng}


def serialize(doc) -> dict:
	out = {f: doc.get(f) for f in FIELDS}
	for f in _DT:
		if out.get(f) is not None and hasattr(out[f], "isoformat"):
			out[f] = out[f].isoformat()
	out["scheduled_time"] = _time_text(out.get("scheduled_time"))
	out["next_action_time"] = _time_text(out.get("next_action_time"))
	out["priority"] = out.get("priority") or None
	out.update(_coordinates(out.get("location_lat"), out.get("location_lng")))
	out.update(
		_derived(
			{
				"physical_status": doc.get("physical_status"),
				"farmer_confirmation": doc.get("farmer_confirmation"),
			}
		)
	)
	if hasattr(doc, "get_doc_before_save"):  # a Document, not a list row
		creation = doc.get("creation")
		out["creation"] = (
			creation.isoformat() if creation is not None and hasattr(creation, "isoformat") else creation
		)
		out["modified_by"] = doc.get("modified_by")
		out["advisory_qa"] = [
			{"question": r.question, "answer": r.answer} for r in (doc.get("advisory_qa") or [])
		]
		out["attachments"] = [_attachment_dict(r, visit_id=doc.name) for r in (doc.get("attachments") or [])]
		out["specializations"] = [r.specialization for r in (doc.get("specializations") or [])]
	return out


def assigned_by_from_owner(owner: str | None, *, full_names: dict[str, str] | None = None) -> str | None:
	"""List/timeline ``assigned_by``: ``you`` for the session user, else User.full_name."""
	if not owner:
		return None
	if owner == frappe.session.user:
		return "you"
	if full_names is not None:
		return full_names.get(owner) or owner
	return frappe.db.get_value("User", owner, "full_name") or owner


def _visit_sms_text(*, da_name: str, scheduled_date, scheduled_time) -> str:
	return (
		f"Dear Farmer, your DA {da_name} will visit you on {getdate(scheduled_date)} "
		f"at {format_time(scheduled_time, 'HH:mm')}."
	)


def _require_visit_geo(codes: dict) -> dict:
	"""region / zone / woreda / kebele Link values from the plan codes.

	Codes outside the caller's User Permissions raise PermissionError and unknown codes raise
	ValidationError (``apply_geo_user_permissions``); the kebele must sit in the given woreda,
	zone and region.
	"""
	asked = {key: require_text(codes.get(key), key) for key in GEO_FILTER_DOCTYPES}
	apply_geo_user_permissions(asked)
	links = {key.removesuffix("_code"): code for key, code in asked.items()}
	chain = geo.ancestors_of_kebele(links["kebele"])
	for key in GEO_FILTER_DOCTYPES:
		field = key.removesuffix("_code")
		if chain[field] != links[field]:
			frappe.throw(
				_("kebele_code {0} is not in {1} {2}.").format(links["kebele"], key, links[field]),
				frappe.ValidationError,
			)
	return links


def plan_visit(
	*,
	farmer_id: str,
	farmer_name: str,
	scheduled_date,
	scheduled_time,
	visit_type: str | None = None,
	purpose: str | None = None,
	duration_min: int | None = None,
	priority: str | None = None,
	priority_reason: str | None = None,
	plot_ref: str | None = None,
	plot_name: str | None = None,
	region_code: str | None = None,
	zone_code: str | None = None,
	woreda_code: str | None = None,
	kebele_code: str | None = None,
	location: dict | None = None,
	notify_farmer_sms: bool = False,
	farmer_mobile: str | None = None,
	advisory_qa: list[dict] | None = None,
	user: str | None = None,
	da_id: str | None = None,
	client_op_id: str | None = None,
) -> dict:
	"""Plan one visit. ``user`` is required from the FE.

	No role / scope / permission helpers here — Frappe DocType Role permissions + User Permissions own access.
	``da_id`` is optional (DocType ``fetch_from: user.username`` when present). Body ``da_id`` is
	legacy/envelope only. ``farmer_name`` is an FE snapshot (required DocType field); no registry lookup.
	``notify_farmer_sms`` must be an explicit bool from the API; ``farmer_mobile`` is required when true.
	``plot_ref`` is optional. An open visit covering the same specialization raises
	``VisitSchedulingConflict`` (HTTP 409): without ``plot_ref`` any open visit of the
	farmer conflicts; with it, one on the same plot or one with no plot.
	"""
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	farmer_name = (farmer_name or "").strip()
	if not farmer_name:
		frappe.throw(_("farmer_name is required."), frappe.ValidationError)
	plot_ref = (plot_ref or "").strip() or None
	visit_type = require_text(visit_type, "visit_type")
	scheduled_date = require_text(scheduled_date, "scheduled_date")
	scheduled_time = require_text(scheduled_time, "scheduled_time")
	if cint(duration_min) < 1:
		frappe.throw(
			_("duration_min is required and must be a positive whole number."), frappe.ValidationError
		)
	geo_links = _require_visit_geo(
		{
			"region_code": region_code,
			"zone_code": zone_code,
			"woreda_code": woreda_code,
			"kebele_code": kebele_code,
		}
	)
	user = (user or "").strip()
	if not user:
		frappe.throw(_("user is required."), frappe.ValidationError)
	# A DA gets a User here at their first DA app sign-in; another app can name them before that.
	if not frappe.db.exists("User", user):
		frappe.throw(
			_(
				"This Development Agent has not signed in to the DA app yet. Ask them to sign in once, then schedule the visit."
			),
			frappe.ValidationError,
		)
	# ``da_id`` kept for API/batch envelope compatibility; optional on the row.

	farmer_mobile = (farmer_mobile or "").strip() or None
	if notify_farmer_sms:
		if not farmer_mobile:
			frappe.throw(
				_("farmer_mobile is required when notify_farmer_sms is true."), frappe.ValidationError
			)
		if not clean_mobile(farmer_mobile):
			frappe.throw(_("farmer_mobile is not a valid mobile number."), frappe.ValidationError)

	if client_op_id:
		existing = frappe.db.get_value("DA Visit", {"client_op_id": client_op_id}, "name")
		if existing:
			return serialize(frappe.get_doc("DA Visit", existing))

	# ``da_id`` is optional — do not require / stamp from User.username on plan.
	# DocType fetch_from still fills when the User has a username.
	# registry_da = frappe.db.get_value("User", user, "username")
	# if not registry_da:
	# 	frappe.throw(_("user has no DA Registry ID."), frappe.ValidationError)
	new_specializations = spec_svc.derive_visit_specializations(visit_type, "")
	conflict = spec_svc.find_open_visit_conflict(farmer_id, plot_ref, new_specializations)
	if conflict:
		where = (
			_("farmer {0} on plot {1}").format(farmer_id, conflict["plot_ref"])
			if conflict["plot_ref"]
			else _("farmer {0}").format(farmer_id)
		)
		frappe.throw(
			_("A {0} visit ({1}) is already open for {2} ({3}).").format(
				conflict["conflicting_visit_type"],
				conflict["conflicting_visit_id"],
				where,
				", ".join(conflict["blocked_specializations"]),
			),
			spec_svc.VisitSchedulingConflict,
			title=_("Visit Scheduling Conflict"),
		)

	location = location or {}
	doc = frappe.get_doc(
		{
			"doctype": "DA Visit",
			"user": user,
			# Optional: DocType fetch_from fills when User.username is set.
			# "da_id": registry_da,
			"farmer_id": farmer_id,
			"farmer_name": farmer_name,
			"visit_type": visit_type,
			"purpose": purpose,
			"scheduled_date": scheduled_date,
			"scheduled_time": scheduled_time,
			"duration_min": cint(duration_min),
			"priority": priority,
			"priority_reason": priority_reason,
			"plot_ref": plot_ref,
			"plot_name": plot_name.strip() if plot_name else None,
			**geo_links,
			"location_lat": location.get("lat"),
			"location_lng": location.get("lng"),
			"notify_farmer_sms": 1 if notify_farmer_sms else 0,
			"farmer_mobile": farmer_mobile,
			"source": "Planned",
			"client_op_id": client_op_id,
		}
	)
	if visit_type == "Advisory":
		for row in advisory_qa or []:
			if (row.get("question") or "").strip():
				doc.append(
					"advisory_qa",
					{"question": row["question"].strip(), "answer": (row.get("answer") or "").strip()},
				)

	spec_svc.set_visit_specializations(doc, new_specializations)
	doc.insert()

	if notify_farmer_sms and farmer_mobile:
		# Messaging owns outbox insert + after-commit dispatch; queue_sms never raises.
		da_name = user_full_names({doc.user}).get(doc.user) or doc.user or "DA"
		queue_sms(
			recipient=farmer_mobile,
			text=_visit_sms_text(
				da_name=da_name, scheduled_date=doc.scheduled_date, scheduled_time=doc.scheduled_time
			),
			purpose="transactional",
			source_reference=doc.name,
			reference_doctype="DA Visit",
			reference_name=doc.name,
			event="visit.planned.sms",
		)

	return serialize(doc)


def plan_visits_batch(
	*,
	visits: list,
	user: str | None = None,
	da_id: str | None = None,
) -> dict:
	"""Plan up to MAX_BATCH_VISITS visits sequentially in one request.

	Partial success: each item is independent. Failures echo the received item
	plus the exact error so the client can correct and resubmit.
	"""
	if not visits:
		frappe.throw(_("visits must not be empty."), frappe.ValidationError)
	if len(visits) > MAX_BATCH_VISITS:
		frappe.throw(
			_("At most {0} visits can be planned at once.").format(MAX_BATCH_VISITS),
			frappe.ValidationError,
		)
	if any(not isinstance(item, dict) for item in visits):
		frappe.throw(_("visits items must be objects."), frappe.ValidationError)

	seen_farmers: set[str] = set()
	for item in visits:
		fid = (item.get("farmer_id") or "").strip()
		if not fid:
			continue
		if fid in seen_farmers:
			frappe.throw(_("Duplicate farmer_id in visits."), frappe.ValidationError)
		seen_farmers.add(fid)

	envelope_user = (user or "").strip() or None
	created: list[dict] = []
	failed: list[dict] = []
	for item in visits:
		request_echo = dict(item)
		try:
			created.append(
				plan_visit(
					farmer_id=(item.get("farmer_id") or "").strip(),
					farmer_name=(item.get("farmer_name") or "").strip(),
					scheduled_date=item.get("scheduled_date"),
					scheduled_time=item.get("scheduled_time"),
					visit_type=item.get("visit_type"),
					purpose=item.get("purpose"),
					duration_min=item.get("duration_min"),
					priority=item.get("priority"),
					priority_reason=item.get("priority_reason"),
					plot_ref=item.get("plot_ref"),
					plot_name=item.get("plot_name"),
					region_code=item.get("region_code"),
					zone_code=item.get("zone_code"),
					woreda_code=item.get("woreda_code"),
					kebele_code=item.get("kebele_code"),
					location=item.get("location") or None,
					notify_farmer_sms=require_bool(item.get("notify_farmer_sms"), "notify_farmer_sms"),
					farmer_mobile=(item.get("farmer_mobile") or "").strip() or None,
					advisory_qa=item.get("advisory_qa") or None,
					user=(item.get("user") or envelope_user or "").strip(),
					da_id=item.get("da_id") or da_id,
					client_op_id=item.get("client_op_id") or None,
				)
			)
		except (frappe.ValidationError, frappe.PermissionError) as exc:
			frappe.clear_messages()
			message = str(exc)
			code = "conflict" if isinstance(exc, spec_svc.VisitSchedulingConflict) else "validation"
			failed.append({"status": "failed", "error": message, "code": code, "request": request_echo})
		except Exception:
			frappe.clear_messages()
			frappe.log_error(title="plan_visits_batch item failed", message=frappe.get_traceback())
			failed.append(
				{
					"status": "failed",
					"error": _("Could not plan this visit."),
					"code": "error",
					"request": request_echo,
				}
			)

	return {
		"created": created,
		"failed": failed,
		"summary": {"total": len(visits), "created": len(created), "failed": len(failed)},
	}


def get_visit(name: str) -> dict:
	return serialize(frappe.get_doc("DA Visit", name))


def start_visit(
	name: str,
	*,
	arrived_at=None,
	gps: dict | None = None,
	farmer_present: bool = True,
	client_op_id: str | None = None,
) -> dict:
	doc = frappe.get_doc("DA Visit", name)
	if client_op_id and doc.physical_status == IN_PROGRESS:
		return serialize(doc)
	doc.start_visit(arrived_at=arrived_at, gps=gps, farmer_present=farmer_present)
	return serialize(doc)


def submit_outcome(name: str, *, client_op_id: str | None = None, **outcome) -> dict:
	doc = frappe.get_doc("DA Visit", name)
	if client_op_id and doc.physical_status == COMPLETE and doc.outcome_client_op_id == client_op_id:
		return {**serialize(doc), "follow_up_skipped": None}
	follow_up_skipped = doc.submit_outcome(**outcome)
	if client_op_id:
		doc.db_set("outcome_client_op_id", client_op_id, update_modified=False)
	doc.reload()
	return {**serialize(doc), "follow_up_skipped": follow_up_skipped}


EVIDENCE_TYPES: dict[str, str] = {
	"jpg": "image",
	"jpeg": "image",
	"png": "image",
	"webp": "image",
	"pdf": "pdf",
	"mp3": "audio",
}
EVIDENCE_MIME: dict[str, str] = {
	"jpg": "image/jpeg",
	"jpeg": "image/jpeg",
	"png": "image/png",
	"webp": "image/webp",
	"pdf": "application/pdf",
	"mp3": "audio/mpeg",
}
DEFAULT_EVIDENCE_MAX_MB = 10


def _evidence_max_bytes() -> int:
	"""Max evidence size from DA Storage Settings; default 10 MB when unset or non-positive."""
	settings = frappe.get_cached_doc(STORAGE_SETTINGS_DOCTYPE)
	mb = settings.get("da_evidence_max_mb")
	try:
		mb_int = int(mb) if mb not in (None, "") else 0
	except TypeError, ValueError:
		mb_int = 0
	if mb_int <= 0:
		mb_int = DEFAULT_EVIDENCE_MAX_MB
	return mb_int * 1024 * 1024


def _looks_like_mp3(content: bytes) -> bool:
	"""True for ID3-tagged or MPEG-frame MP3 payloads (voice notes)."""
	if content.startswith(b"ID3"):
		return True
	return len(content) >= 2 and content[0] == 0xFF and (content[1] & 0xE0) == 0xE0


def validate_evidence(content: bytes, filename: str) -> str:
	"""Refuse evidence that is too large, wrong type, or whose bytes do not match the extension."""
	if not content:
		frappe.throw(_("file is required."), frappe.ValidationError)
	max_bytes = _evidence_max_bytes()
	if len(content) > max_bytes:
		frappe.throw(
			_("File is larger than {0} MB.").format(max_bytes // (1024 * 1024)),
			frappe.ValidationError,
		)
	ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
	kind = EVIDENCE_TYPES.get(ext)
	if not kind:
		frappe.throw(
			_("File type .{0} is not accepted; use {1}.").format(
				ext or "?", ", ".join(sorted(EVIDENCE_TYPES))
			),
			frappe.ValidationError,
		)
	if kind == "pdf":
		try:
			if not content.startswith(b"%PDF-"):
				raise ValueError("missing PDF header")
			PdfReader(BytesIO(content))
		except Exception:
			frappe.throw(_("The file is not a readable PDF."), frappe.ValidationError)
		return kind
	if kind == "audio":
		if not _looks_like_mp3(content):
			frappe.throw(_("The file is not a readable MP3."), frappe.ValidationError)
		return kind
	try:
		with Image.open(BytesIO(content)) as img:
			img.verify()
	except Exception:
		frappe.throw(_("The file is not a readable image."), frappe.ValidationError)
	return kind


def _view_url(visit_id: str, attachment_name: str | None) -> str | None:
	if not visit_id or not attachment_name:
		return None
	return f"{_API_PREFIX}/visits/{visit_id}/attachments/{attachment_name}/view"


def _attachment_dict(row, *, visit_id: str | None = None) -> dict:
	"""FE shape: id for view URL, name = original file name for display."""
	parent = visit_id or getattr(row, "parent", None)
	file_url = row.file or ""
	return {
		"id": row.name,
		"name": evidence_file_name(file_url),
		"file": file_url,
		"view_url": _view_url(parent, row.name),
		"kind": row.kind,
		"content_hash": row.content_hash,
		"captured_at": row.captured_at.isoformat() if row.captured_at else None,
		"gps": {"lat": row.gps_lat, "lng": row.gps_lng},
		"sync_state": row.sync_state,
	}


def list_attachments(visit_id: str) -> list[dict]:
	"""Evidence rows on a visit, table order (DocPerm via get_doc)."""
	doc = frappe.get_doc("DA Visit", visit_id)
	return [_attachment_dict(r, visit_id=doc.name) for r in (doc.get("attachments") or [])]


def add_attachment(
	name: str,
	*,
	content: bytes,
	filename: str,
	kind: str = "Crop",
	gps: dict | None = None,
	captured_at=None,
	content_hash: str | None = None,
) -> dict:
	"""Store one piece of geo-tagged evidence on a visit (duplicates by content hash)."""
	validate_evidence(content, filename)
	doc = frappe.get_doc("DA Visit", name)
	if doc.physical_status not in (*OPEN_STATES, COMPLETE):
		frappe.throw(_("Visit {0} is closed; evidence cannot be added.").format(name), frappe.ValidationError)
	digest = hashlib.sha256(content).hexdigest()
	if content_hash and content_hash.strip().lower() != digest:
		frappe.throw(_("content_hash does not match the uploaded file."), frappe.ValidationError)
	for row in doc.get("attachments") or []:
		if row.content_hash == digest:
			return _attachment_dict(row, visit_id=doc.name)
	safe_name = filename or f"{name}-{digest[:8]}"
	ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
	stored = storage.store_bytes(
		doc.name,
		safe_name,
		content,
		EVIDENCE_MIME.get(ext, "application/octet-stream"),
	)
	storage.link_stored_file(
		stored.file,
		attached_to_doctype="DA Visit",
		attached_to_name=doc.name,
	)
	gps = gps or {}
	row = doc.append(
		"attachments",
		{
			"file": stored.file_url,
			"kind": kind or "Crop",
			"content_hash": digest,
			"captured_at": get_datetime(captured_at) if captured_at else now_datetime(),
			"gps_lat": gps.get("lat"),
			"gps_lng": gps.get("lng"),
			"sync_state": "Accepted",
		},
	)
	doc.save()
	return _attachment_dict(row, visit_id=doc.name)


def read_attachment(visit_id: str, attachment_name: str) -> tuple[dict, bytes]:
	"""Return (attachment row dict, bytes) for a visit evidence file the caller may read."""
	doc = frappe.get_doc("DA Visit", visit_id)
	row = next((r for r in (doc.get("attachments") or []) if r.name == attachment_name), None)
	if not row:
		raise frappe.DoesNotExistError(
			_("Attachment {0} not found on visit {1}.").format(attachment_name, visit_id)
		)
	content = storage.read_bytes(row.file)
	if content is None:
		raise frappe.DoesNotExistError(_("Attachment {0} has no readable file.").format(attachment_name))
	return _attachment_dict(row, visit_id=doc.name), content


def list_farmer_attachments(farmer_id: str, *, limit: int = 50, start: int = 0) -> list[dict]:
	"""Every visit document of a farmer, newest first, whoever planned the visit.

	No DocPerm / User Permission / role filter (same farmer-profile contract as Advisory).
	Each row carries ``visit_id`` and ``farmer_id`` alongside the attachment fields.
	"""
	visit_names = frappe.get_all("DA Visit", filters={"farmer_id": farmer_id}, pluck="name")
	if not visit_names:
		return []
	rows = frappe.get_all(
		"DA Visit Attachment",
		filters={"parent": ("in", visit_names), "parenttype": "DA Visit", "parentfield": "attachments"},
		fields=[
			"name",
			"file",
			"kind",
			"content_hash",
			"captured_at",
			"gps_lat",
			"gps_lng",
			"sync_state",
			"parent",
		],
		order_by="captured_at desc, creation desc",
		limit_page_length=max(1, min(int(limit), 500)),
		limit_start=max(0, int(start)),
	)
	return [
		{**_attachment_dict(r, visit_id=r.parent), "visit_id": r.parent, "farmer_id": farmer_id} for r in rows
	]


def read_farmer_attachment(farmer_id: str, attachment_id: str) -> tuple[dict, bytes, str]:
	"""A farmer's visit document by id, regardless of visit scope (Garage bytes only)."""
	row = frappe.db.get_value(
		"DA Visit Attachment",
		attachment_id,
		[
			"name",
			"file",
			"kind",
			"content_hash",
			"captured_at",
			"gps_lat",
			"gps_lng",
			"sync_state",
			"parent",
		],
		as_dict=True,
	)
	if not row or frappe.db.get_value("DA Visit", row.parent, "farmer_id") != farmer_id:
		raise frappe.DoesNotExistError(
			_("Document {0} not found for farmer {1}.").format(attachment_id, farmer_id)
		)
	content = storage.read_bytes(row.file)
	if content is None:
		raise frappe.DoesNotExistError(
			_("Document {0} not found for farmer {1}.").format(attachment_id, farmer_id)
		)
	meta = {
		**_attachment_dict(row, visit_id=row.parent),
		"visit_id": row.parent,
		"farmer_id": farmer_id,
	}
	return meta, content, evidence_content_type(row.file)


def evidence_file_name(file_pointer: str | None) -> str:
	"""Original basename from an `s3://.../{uuid}-{name}` Garage pointer."""
	if not file_pointer:
		return "evidence"
	name = file_pointer.rsplit("/", 1)[-1] or "evidence"
	if storage.is_s3_uri(file_pointer) and "-" in name:
		prefix, rest = name.split("-", 1)
		if len(prefix) == 32 and all(c in "0123456789abcdef" for c in prefix) and rest:
			return rest
	return name


def evidence_content_type(file_pointer: str | None) -> str:
	"""Best-effort MIME type from a stored pointer."""
	ext = evidence_file_name(file_pointer).rsplit(".", 1)
	return (
		EVIDENCE_MIME.get(ext[-1].lower(), "application/octet-stream")
		if len(ext) == 2
		else "application/octet-stream"
	)


def _week_range(week: str | None) -> tuple[date, date, str]:
	"""Monday..Sunday of an ISO week ("2026-W42"); the current week when not given."""
	if week:
		m = re.fullmatch(r"(\d{4})-W(\d{1,2})", str(week).strip().upper())
		if not m:
			frappe.throw(_("week must look like 2026-W42."), frappe.ValidationError)
		try:
			start = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
		except ValueError:
			frappe.throw(_("{0} is not a valid ISO week.").format(week), frappe.ValidationError)
	else:
		iso = getdate().isocalendar()
		start = date.fromisocalendar(iso[0], iso[1], 1)
	iso = start.isocalendar()
	return start, start + timedelta(days=6), f"{iso[0]}-W{iso[1]:02d}"


def activity_report(*, week: str | None = None, da_id: str | None = None) -> dict:
	"""Weekly activity report from DA Visit rows (one scoped get_list)."""
	da_id = (da_id or "").strip()
	# A DA reports on themselves by default. Every User has a username (Frappe fills it from
	# the first name), so the fallback is for the Development Agent role only: an officer
	# must name the DA.
	if not da_id and C.ROLE_DA in frappe.get_roles():
		da_id = frappe.db.get_value("User", frappe.session.user, "username")
	if not da_id:
		frappe.throw(_("da_id is required."), frappe.ValidationError)
	start, end, label = _week_range(week)
	start_dt = datetime.combine(start, time.min)
	end_dt = datetime.combine(end, time.max)
	rows = frappe.get_list(
		"DA Visit",
		filters={"da_id": da_id},
		or_filters=[
			["completed_at", "between", [start_dt, end_dt]],
			["scheduled_date", "between", [start, end]],
		],
		fields=[
			"name",
			"farmer_id",
			"farmer_name",
			"kebele",
			"visit_type",
			"purpose",
			"outcome",
			"advice_given",
			"follow_up_task",
			"completed_at",
			"scheduled_date",
			"physical_status",
		],
		order_by="completed_at desc",
		limit_page_length=0,
	)
	done = [
		r
		for r in rows
		if r.physical_status == COMPLETE
		and r.completed_at
		and start_dt <= get_datetime(r.completed_at) <= end_dt
	]
	planned = sum(
		1
		for r in rows
		if r.physical_status in PLANNED_STATES
		and r.scheduled_date
		and start <= getdate(r.scheduled_date) <= end
	)
	return {
		"da_id": da_id,
		"week": label,
		"from": str(start),
		"to": str(end),
		"visits_completed": len(done),
		"visits_planned": planned,
		"farmers_reached": len({r.farmer_id for r in done if r.farmer_id}),
		"advisories_issued": sum(
			1 for r in done if r.visit_type == "Advisory" or (r.advice_given or "").strip()
		),
		"issues_raised": 0,
		"follow_ups": sum(1 for r in done if r.follow_up_task),
		"outcomes": [
			{
				"visit_id": r.name,
				"farmer_id": r.farmer_id,
				"farmer_name": r.farmer_name,
				"kebele": r.kebele,
				"purpose": r.purpose or r.visit_type,
				"summary": r.outcome,
				"completed_at": r.completed_at.isoformat() if r.completed_at else None,
			}
			for r in done
		],
	}


def reschedule_visit(name: str, *, scheduled_date, scheduled_time, reason: str | None = None) -> dict:
	doc = frappe.get_doc("DA Visit", name)
	return serialize(doc.reschedule(scheduled_date, scheduled_time, reason))


def cancel_visit(name: str, *, reason: str | None = None) -> dict:
	doc = frappe.get_doc("DA Visit", name)
	doc.cancel_visit(reason)
	return serialize(doc)


def _visit_list_filters(
	*,
	from_date=None,
	to_date=None,
	date=None,
	status: str | None = None,
	farmer_id: str | None = None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
) -> dict:
	"""Shared filters for list and summary. Query args only narrow the permission-visible set."""
	filters: dict = {}
	if date:
		filters["scheduled_date"] = getdate(date)
	elif from_date and to_date:
		filters["scheduled_date"] = ("between", [getdate(from_date), getdate(to_date)])
	if farmer_id:
		filters["farmer_id"] = farmer_id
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

	if status == "Completed":
		filters["physical_status"] = COMPLETE
	elif status == "Planned":
		filters["physical_status"] = ("in", list(OPEN_STATES))
	elif status:
		filters["physical_status"] = status
	return filters


def list_visits(
	*,
	from_date=None,
	to_date=None,
	date=None,
	status: str | None = None,
	farmer_id: str | None = None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
	limit: int = 50,
	start: int = 0,
) -> tuple[list[dict], int]:
	"""Visits visible via Role DocPerm + User Permissions. Optional query args narrow that set."""
	filters = _visit_list_filters(
		from_date=from_date,
		to_date=to_date,
		date=date,
		status=status,
		farmer_id=farmer_id,
		da_id=da_id,
		region=region,
		zone=zone,
		woreda=woreda,
		kebele=kebele,
	)
	limit = max(1, min(int(limit), 500))
	start = max(0, int(start))
	rows = frappe.get_list(
		"DA Visit",
		filters=filters,
		fields=[*FIELDS, "owner"],
		order_by="scheduled_date asc, scheduled_time asc",
		limit_page_length=limit,
		limit_start=start,
	)
	owners = {row["owner"] for row in rows if row.get("owner")}
	full_names = {
		user.name: user.full_name or user.name
		for user in (
			frappe.get_all("User", filters={"name": ("in", list(owners))}, fields=["name", "full_name"])
			if owners
			else ()
		)
	}
	for row in rows:
		row["assigned_by"] = assigned_by_from_owner(row.pop("owner", None), full_names=full_names)
		row["scheduled_time"] = _time_text(row.get("scheduled_time"))
		row["next_action_time"] = _time_text(row.get("next_action_time"))
		row["priority"] = row.get("priority") or None
		row.update(_coordinates(row.get("location_lat"), row.get("location_lng")))
	return rows, len(rows)


def summarize_visits(
	*,
	from_date=None,
	to_date=None,
	date=None,
	status: str | None = None,
	farmer_id: str | None = None,
	da_id: str | None = None,
	region: str | None = None,
	zone: str | None = None,
	woreda: str | None = None,
	kebele: str | None = None,
) -> dict[str, int]:
	"""Permission-aware status counts for the same filter set as ``list_visits``."""
	filters = _visit_list_filters(
		from_date=from_date,
		to_date=to_date,
		date=date,
		status=status,
		farmer_id=farmer_id,
		da_id=da_id,
		region=region,
		zone=zone,
		woreda=woreda,
		kebele=kebele,
	)
	status_rows = frappe.get_list(
		"DA Visit",
		filters=filters,
		fields=["physical_status", {"COUNT": "*", "as": "count"}],
		group_by="physical_status",
		order_by="",  # required for COUNT on PostgreSQL
	)
	by_status = {r.physical_status: int(r.count or 0) for r in status_rows}
	planned = sum(by_status.get(s, 0) for s in OPEN_STATES)
	missed_rows = frappe.get_list(
		"DA Visit",
		filters=filters,
		or_filters=[["physical_status", "=", MISSED], ["is_missed", "=", 1]],
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
	)
	out = {
		"total": sum(by_status.values()),
		"planned": planned,
		"completed": by_status.get(COMPLETE, 0),
		"missed": int(missed_rows[0].count or 0) if missed_rows else 0,
		"cancelled": by_status.get(CANCELLED, 0),
		"in_progress": by_status.get(IN_PROGRESS, 0),
		"superseded": by_status.get(SUPERSEDED, 0),
		"rescheduled": 0,
	}
	reschedule_filters = {**filters, "is_reschedule": 1}
	reschedule_rows = frappe.get_list(
		"DA Visit",
		filters=reschedule_filters,
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
	)
	if reschedule_rows:
		out["rescheduled"] = int(reschedule_rows[0].count or 0)
	return out


def mark_past_planned_visits_missed() -> None:
	"""Hourly: Planned visits whose scheduled date and time have passed become Missed + notify DA."""
	rows = frappe.get_all(
		"DA Visit",
		filters={"physical_status": PLANNED, "scheduled_date": ("<=", nowdate())},
		fields=["name", "scheduled_date", "scheduled_time"],
		order_by="scheduled_date asc, scheduled_time asc",
		limit_page_length=_MISSED_JOB_BATCH,
	)
	names = [row.name for row in rows if is_schedule_past(row.scheduled_date, row.scheduled_time)]
	for name in names:
		doc = frappe.get_doc("DA Visit", name)  # Handle race condition
		if doc.physical_status != PLANNED:
			continue
		doc.mark_missed()
		try:
			notify_da(
				doc.da_id,
				kind="Visit",
				title=_("Visit missed: {0}").format(doc.farmer_name or doc.farmer_id or doc.name)[:140],
				body=_("Scheduled for {0} {1}.").format(
					getdate(doc.scheduled_date), format_time(doc.scheduled_time, "HH:mm")
				)
				if doc.scheduled_date
				else None,
				href=f"/visits/{doc.name}",
				event="visit.missed",
				reference_doctype="DA Visit",
				reference_name=doc.name,
			)
		except Exception:
			frappe.log_error(title=f"Visit missed notify failed: {doc.name}")
	if len(rows) >= _MISSED_JOB_BATCH and len(names) == len(rows):
		frappe.enqueue(
			"da_services.services.visits.mark_past_planned_visits_missed",
			queue="short",
			enqueue_after_commit=True,
		)


def list_farmer_advisory(farmer_id: str, *, limit: int = 50, start: int = 0) -> list[dict]:
	"""Every Advisory question and answer of a farmer: one row per question, newest first.

	Each row is ``question``, ``answer``, ``creation`` and ``modified`` of the Q&A row. All of
	the farmer's Advisory visits are read, whoever planned them: no DocPerm, User Permission
	or role filter. Visits with no questions give no row.
	"""
	return frappe.get_all(
		"DA Visit",
		filters=[
			["DA Visit", "farmer_id", "=", farmer_id],
			["DA Visit", "visit_type", "=", "Advisory"],
			["DA Visit Advisory QA", "question", "is", "set"],
		],
		fields=[
			"advisory_qa.question",
			"advisory_qa.answer",
			"advisory_qa.creation",
			"advisory_qa.modified",
		],
		order_by="`tabDA Visit Advisory QA`.creation desc, `tabDA Visit Advisory QA`.idx asc",
		limit_page_length=max(1, min(int(limit), 500)),
		limit_start=max(0, int(start)),
	)


def dashboard_counts(da_id: str, from_date, to_date) -> dict:
	"""Farm visits tile: planned vs completed (one read, counted in Python)."""
	rng = ("between", [getdate(from_date), getdate(to_date)])
	rows = frappe.get_all(
		"DA Visit",
		filters={"da_id": da_id, "scheduled_date": rng},
		fields=["physical_status", "is_reschedule", "is_missed"],
		limit_page_length=0,
	)
	out = {"planned": 0, "completed": 0, "missed": 0, "rescheduled": 0, "in_progress": 0}
	for r in rows:
		status = r.physical_status
		if status in PLANNED_STATES:
			out["planned"] += 1
		if status == COMPLETE:
			out["completed"] += 1
		elif status == IN_PROGRESS:
			out["in_progress"] += 1
		if is_missed_row(status, r.is_missed):
			out["missed"] += 1
		if r.is_reschedule:
			out["rescheduled"] += 1
	return out


def today_items(date=None) -> list[dict]:
	"""Visit rows for Today's Plan (merged with gatherings/tasks in the dashboard service).

	Visibility is Role DocPerm + User Permissions via ``get_list``.
	"""
	d = getdate(date) if date else getdate()
	rows = frappe.get_list(
		"DA Visit",
		filters={
			"scheduled_date": d,
			"physical_status": ("in", [*OPEN_STATES, COMPLETE, MISSED]),
		},
		fields=[
			"name",
			"farmer_id",
			"farmer_name",
			"kebele",
			"visit_type",
			"purpose",
			"scheduled_time",
			"physical_status",
			"farmer_confirmation",
		],
		order_by="scheduled_date asc, scheduled_time asc",
		limit=500,
	)
	items = []
	for r in rows:
		d_ = _derived(r)
		label = r.farmer_name or r.farmer_id
		items.append(
			{
				"kind": "visit",
				"id": r.name,
				"time": get_time(r.scheduled_time).strftime("%H:%M") if r.scheduled_time else None,
				"title": f"Farm visit: {label}" + (f", {r.kebele}" if r.kebele else ""),
				"subtitle": r.purpose or r.visit_type,
				"status": "Done" if d_["ui_status"] == "Completed" else "Upcoming",
				"href": f"/visits/{r.name}",
			}
		)
	return items
