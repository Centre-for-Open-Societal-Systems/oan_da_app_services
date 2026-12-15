"""v1 notifications: the bell list for the signed-in user (data-model 5.10, DA-196).

GET  /api/v1/da-services/notifications?unread=1&limit=20&start=0
GET  /api/v1/da-services/notifications?sent=1&limit=20&start=0   (broadcasts I sent)
POST /api/v1/da-services/notifications/<name>/read
POST /api/v1/da-services/notifications/read-all
POST /api/v1/da-services/notifications/broadcast   (Communications Officer / Admin)

A user only ever sees and changes their own rows; the service enforces it.
"""

from __future__ import annotations

import frappe
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.services import constants as C
from da_services.services import notifications as svc
from da_services.utils.permissions import require_permission


@route("/notifications", methods=("GET",), summary="My notifications")
@frappe.whitelist()
@handle_api_errors
def list_notifications(unread=None, sent=None, limit=20, start=0):
	"""My notifications; with ``sent=1``, the broadcasts I sent instead.

	A sender is not a recipient of their own broadcast, so it never shows in their bell.
	``?sent=1`` lists the DA Broadcast rows the caller created, newest first:

	    {"data": [{"id", "kind": "Broadcast", "title", "body", "href", "source",
	               "scope", "scope_value", "region", "zone", "woreda", "kebele",
	               "recipient_group", "channels", "recipients", "at"}],
	     "meta": {"total", "limit", "start"}}
	"""
	if str(sent).lower() in ("1", "true", "yes"):
		require_permission("DA Broadcast", "read")
		rows, meta = svc.list_sent_broadcasts(limit=limit, start=start)
		return success_response(data=rows, meta=meta)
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


@route("/notifications/broadcast", methods=("POST",), summary="Broadcast a message to DAs")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def broadcast():
	"""Send a Broadcast notification to every DA in a scope (Communications Officer, Admin, DA).

	Request body (JSON):
	    {
	        "title": "Fertiliser distribution starts Monday",   // required, <= 140 chars
	        "body": "Collect vouchers at the Woreda office.",   // optional
	        "href": "/notifications",                           // optional deep link
	        "source": "Weather",                                // optional: Knowledge | Emergency | Weather | Informational
	        "scope": "all" | "region" | "zone" | "woreda" | "kebele",  // default "all"
	        "scope_value": "ET04-W01",                          // required unless scope is "all"
	        "recipient_group": "Development Agents",            // optional: Development Agents | Farmers
	        "channels": ["in_app"],                             // optional: in_app | sms | telegram
	        "client_op_id": "<uuid>"                            // optional idempotency key
	    }

	Scope rule: Admin may target anything; a Communications Officer with no
	Region/Zone/Woreda on their grant is the national desk and may target
	anything; one with a scoped grant may only target inside that scope (a Kebele
	counts as inside its Woreda). A Development Agent may only target a Kebele
	they are posted to (an Effective DA Kebele Assignment).

	Recipients are the Development Agents the sender sees in that area in the My Team list
	(POST /da-agents: the DA Hierarchy nodes the sender may read), so ``recipients`` equals
	that list's total for the area.

	The record keeps the area as Region / Zone / Woreda / Kebele, the recipient group and the
	channels. ``in_app`` goes to each agent's notification bell. ``sms`` goes to each agent's
	mobile number through OAN Messaging (``queue_sms``): the text is ``body`` (``title`` when
	there is none) and must fit one SMS part, and the site must have SMS set up, else 400.
	``Farmers`` and ``telegram`` are refused (400).

	Returns:
	    {"success": true, "data": {"broadcast_id", "scope", "scope_value", "recipients",
	                               "sms_queued", "duplicate"}}

	``sms_queued`` is how many SMS were handed to OAN Messaging: an agent with no valid mobile
	number gets none, so it can be lower than ``recipients``.
	"""
	require_permission("DA Broadcast", "create")

	data = frappe.request.get_json(silent=True) if frappe.request else None
	if not data and frappe.form_dict:
		framework_keys = {"cmd", "_", "sid"}
		data = {k: v for k, v in frappe.form_dict.items() if k not in framework_keys}
	data = data or {}

	out = svc.broadcast(
		title=data.get("title"),
		body=data.get("body"),
		href=data.get("href"),
		scope=data.get("scope") or "all",
		scope_value=data.get("scope_value"),
		client_op_id=data.get("client_op_id"),
		source=data.get("source"),
		recipient_group=data.get("recipient_group"),
		channels=data.get("channels"),
	)
	message = (
		"Broadcast already sent." if out["duplicate"] else f"Broadcast sent to {out['recipients']} DA(s)."
	)
	return success_response(data=out, message=message)
