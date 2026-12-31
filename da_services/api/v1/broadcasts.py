"""v1 broadcasts: the DA Broadcast records.

GET /api/v1/da-services/broadcasts?limit=20&start=0

Sending stays on POST /notifications/broadcast.
"""

from __future__ import annotations

import frappe
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.services import notifications as svc
from da_services.utils.permissions import require_permission


@route("/broadcasts", methods=("GET",), summary="Broadcasts of the caller's area")
@frappe.whitelist()
@handle_api_errors
def list_broadcasts(limit=20, start=0):
	"""The DA Broadcast rows the caller may read, newest first, whoever sent them.

	Read through DocPerm and User Permissions: a caller limited to some areas gets the
	broadcasts of those areas and the ones sent to every area; one with no limit gets all.

	    {"data": [{"id", "broadcast_id", "title", "body", "href", "source",
	               "region", "zone", "woreda", "kebele",
	               "recipient_group", "channels", "recipients",
	               "approval_status", "delivery_status", "can_send",
	               "sent_by_me", "at"}],
	     "meta": {"total", "limit", "start"}}

	``broadcast_id`` is the one POST /notifications/broadcast returned; a recipient's
	notification names it in ``event`` ("broadcast:<broadcast_id>").
	``can_send`` is true when the caller may Send an Approved row that has not been sent yet
	(owner, respective Supervisor, or Admin).
	"""
	require_permission("DA Broadcast", "read")
	rows, meta = svc.list_broadcasts(limit=limit, start=start)
	return success_response(data=rows, meta=meta)
