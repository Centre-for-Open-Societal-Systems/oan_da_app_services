"""v1 notifications: the bell list for the signed-in user (data-model 5.10, DA-196).

GET  /api/v1/da-services/notifications?unread=1&limit=20&start=0
POST /api/v1/da-services/notifications/<name>/read
POST /api/v1/da-services/notifications/read-all
POST /api/v1/da-services/notifications/broadcast   (Communications Officer / Admin)

A user only ever sees and changes their own rows; the service enforces it.
Broadcast may be JSON or multipart (``file`` / ``files`` evidence → Garage).
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import MAX_JSON_FIELD_CHARS
from da_services.services import notifications as svc
from da_services.services.notifications import BroadcastEvidenceFile
from da_services.utils.permissions import require_permission

_UPLOAD_KEYS = ("files", "file")
MAX_BROADCAST_EVIDENCE_FILES = 5


@route("/notifications", methods=("GET",), summary="My notifications")
@frappe.whitelist()
@handle_api_errors
def list_notifications(unread=None, limit=20, start=0):
	require_permission("DA Notification", "read")
	want_unread = str(unread).lower() in ("1", "true", "yes") if unread is not None else False
	rows, meta = svc.list_notifications(unread=want_unread, limit=limit, start=start)
	return success_response(data=rows, meta=meta)


@route("/notifications/read-all", methods=("POST",), summary="Mark all my notifications read")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def read_all():
	require_permission("DA Notification", "read")
	return success_response(data=svc.mark_all_read(), message="All notifications marked read")


@route("/notifications/<notification_id>/read", methods=("POST",), summary="Mark one notification read")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def read_one(notification_id: str):
	require_permission("DA Notification", "read")
	return success_response(data=svc.mark_read(notification_id), message="Notification marked read")


def _parse_channels(raw):
	"""JSON list, repeated form keys, or a comma/single token from multipart form fields."""
	if raw is None or raw == "":
		return None
	if isinstance(raw, list):
		return raw
	form = getattr(getattr(frappe, "request", None), "form", None)
	if form is not None:
		many = form.getlist("channels")
		if len(many) > 1:
			return list(many)
	if not isinstance(raw, str):
		return raw
	text = raw.strip()
	if not text:
		return None
	if text.startswith("["):
		if len(text) > MAX_JSON_FIELD_CHARS:
			frappe.throw(_("channels is too large."), frappe.ValidationError)
		try:
			parsed = json.loads(text)
		except ValueError:
			frappe.throw(_("channels must be JSON."), frappe.ValidationError)
		return parsed
	return [part.strip() for part in text.split(",") if part.strip()]


def _read_broadcast_uploads() -> list[BroadcastEvidenceFile]:
	"""Evidence parts from multipart ``file`` / ``files`` (empty filename parts ignored).

	At most ``MAX_BROADCAST_EVIDENCE_FILES`` parts; the count is checked before reading bytes.
	"""
	if not frappe.request or not getattr(frappe.request, "files", None):
		return []
	uploads = [
		upload
		for key in _UPLOAD_KEYS
		for upload in frappe.request.files.getlist(key)
		if upload and upload.filename
	]
	if not uploads:
		return []
	if len(uploads) > MAX_BROADCAST_EVIDENCE_FILES:
		frappe.throw(
			_("At most {0} files may be sent in one request.").format(MAX_BROADCAST_EVIDENCE_FILES),
			frappe.ValidationError,
		)
	return [BroadcastEvidenceFile(upload.filename, upload.read()) for upload in uploads]


@route("/notifications/broadcast", methods=("POST",), summary="Broadcast a message to DAs")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def broadcast():
	"""Send a Broadcast notification to every DA in an area (DA Broadcast `create`).

	Request body (JSON) or multipart form fields:
	    {
	        "title": "Fertiliser distribution starts Monday",   // required, <= 140 chars
	        "body": "Collect vouchers at the Woreda office.",   // optional
	        "href": "/notifications",                           // optional deep link
	        "source": "Weather",                                // optional: Knowledge | Emergency | Weather | Informational
	        "region": "ET04",                                   // optional area codes: the lowest one
	        "zone": "ET04-Z01",                                 //   sent is the area reached; none sent
	        "woreda": "ET04-W01",                               //   is every area. The levels above it
	        "kebele": "ET04-W01-K01",                           //   may be left out.
	        "recipient_group": "Development Agents",            // optional: Development Agents | Farmers
	        "channels": ["in_app"]                              // optional: in_app | sms | telegram
	    }

	Multipart may also include ``file`` / ``files`` evidence (Garage via DA Storage Settings),
	at most five parts. Form ``channels`` may be a JSON list string (e.g. ``["sms"]``),
	repeated keys, or a comma-separated list.

	Codes that do not belong together (a Woreda outside the Zone sent with it) are refused (400).
	So are the former ``scope`` / ``scope_value``: ignoring them would send to every area.

	Who may send is the create permission on DA Broadcast, and where is the sender's User
	Permissions on the area doctypes: an area outside them is a 403, and so is no area at all for
	a sender limited to some areas.

	Development Agents create with ``approval_status=Pending`` (no delivery yet); Approve/Reject
	is ``POST /approvals/action``, then ``POST /notifications/broadcast/<id>/send`` queues delivery.
	Comms / Admin / Supervisor create as Approved with ``delivery_status=Queued`` and background
	jobs run immediately.

	An area with none of the sender's Development Agents is refused (400). The text of an ``sms`` is
	``body`` (``title`` when there is none); it must fit one SMS part and the site must have SMS set
	up, else 400. ``telegram`` sends the same text to the Telegram chat linked to each recipient's
	phone number (none when the number has no linked chat); the site must have Telegram set up and
	the text be at most 4096 characters, else 400. ``Farmers`` takes ``sms``, ``telegram`` or both,
	else 400.

	Returns:
	    {"success": true, "data": {"broadcast_id", "region", "zone", "woreda", "kebele",
	                               "recipients", "approval_status", "delivery_status",
	                               "can_send", "evidence"}}

	``recipients`` is the Development Agents the sender's list shows for the area; 0 for farmers,
	who are counted by the job. ``evidence`` is ``[{document_id, file_name}]`` (empty when none).
	"""
	require_permission("DA Broadcast", "create")

	data = frappe.request.get_json(silent=True) if frappe.request else None
	if not data and frappe.form_dict:
		framework_keys = {"cmd", "_", "sid"}
		data = {k: v for k, v in frappe.form_dict.items() if k not in framework_keys}
	data = data or {}
	if "scope" in data or "scope_value" in data:
		frappe.throw(
			_("scope and scope_value are no longer accepted; send region, zone, woreda or kebele."),
			frappe.ValidationError,
		)

	out = svc.broadcast(
		title=data.get("title"),
		body=data.get("body"),
		href=data.get("href"),
		region=data.get("region"),
		zone=data.get("zone"),
		woreda=data.get("woreda"),
		kebele=data.get("kebele"),
		source=data.get("source"),
		recipient_group=data.get("recipient_group"),
		channels=_parse_channels(data.get("channels")),
		files=_read_broadcast_uploads(),
	)
	if out["approval_status"] == svc.APPROVAL_PENDING:
		message = "Broadcast submitted for approval."
	elif out["recipients"]:
		message = f"Broadcast queued for {out['recipients']} DA(s)."
	else:
		message = "Broadcast queued. Farmers will receive it by SMS shortly."
	return success_response(data=out, message=message)


@route(
	"/notifications/broadcast/<broadcast_id>/send",
	methods=("POST",),
	summary="Send an approved broadcast",
)
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def send_broadcast(broadcast_id: str):
	"""Queue delivery for an Approved DA Broadcast.

	Allowed callers: the owning DA, that DA's respective Supervisor, or Admin / System Manager.
	Requires ``approval_status=Approved`` and empty ``delivery_status``. Supervisors Approve via
	``POST /approvals/action`` first. When Supervisor/Admin Sends, the owner gets a
	``broadcast_live`` notification. Returns the same shape as create after send.
	"""
	require_permission("DA Broadcast", "create")
	out = svc.send_broadcast(broadcast_id)
	if out["recipients"]:
		message = f"Broadcast queued for {out['recipients']} DA(s)."
	else:
		message = "Broadcast queued. Farmers will receive it by SMS shortly."
	return success_response(data=out, message=message)
