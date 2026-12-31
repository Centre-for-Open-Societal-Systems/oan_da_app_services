"""Common document view API.

GET /api/v1/da-services/documents/<document_id>?registry=da → DA Registry presigned URL
GET /api/v1/da-services/documents/<document_id>?registry=da-services → Garage (broadcast evidence)

``registry`` query param is required (no default).
"""

from __future__ import annotations

import frappe
from frappe import _
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import request_fields
from da_services.services import registry_documents as svc


@route(
	"/documents/<document_id>",
	methods=("GET",),
	summary="Short-lived link for a document_id (pluggable; registry required)",
)
@frappe.whitelist()
@handle_api_errors
def get_document(document_id: str, **kwargs):
	"""Query: ``registry`` required (``da`` | ``da-services``). Returns ``{document_id, url, registry}``."""
	data = svc.document_link(
		document_id=document_id,
		registry=request_fields(kwargs, "registry").get("registry"),
	)
	return success_response(data=data, message=_("OK"))
