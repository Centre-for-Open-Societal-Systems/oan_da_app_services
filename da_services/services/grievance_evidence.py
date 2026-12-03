"""Evidence on a grievance: the one rule DA Services adds to the Grievance Service's own.

The service reads an attachment by its id alone (``GET /v1/attachments/{id}/view``) and
checks it against the configured Development Agent account, not against a ticket. The DA
route names the ticket, so the attachment must be one of that ticket's. The farmer
documents route names the farmer instead, so the attachment must be one of that
farmer's grievance documents (as the caller is allowed to see them upstream).
"""

import frappe
from frappe import _

from da_services.integrations.grievance.client import get_client


def _attachment_id(row: dict) -> str | None:
	"""Upstream names the id ``attachment`` on upload/farmer rows and ``name`` on ticket lists."""
	return row.get("attachment") or row.get("name")


def _find(rows, attachment_id: str) -> dict | None:
	return next((r for r in rows if isinstance(r, dict) and _attachment_id(r) == attachment_id), None)


def read_attachment(ticket_id: str, attachment_id: str) -> tuple[dict, bytes]:
	"""The attachment's row and its bytes, when it is on this ticket."""
	client = get_client()
	row = _find(client.list_attachments(ticket_id), attachment_id)
	if row is None:
		frappe.throw(
			_("Document {0} not found on grievance {1}.").format(attachment_id, ticket_id),
			frappe.DoesNotExistError,
		)
	return row, client.get_attachment_content(attachment_id)


def read_farmer_attachment(
	farmer_id: str, attachment_id: str, *, page: int = 1, page_size: int = 20
) -> tuple[dict, bytes]:
	"""The attachment's row and its bytes, when it is on the given page of this farmer's documents.

	The FE only opens documents from the list page it is showing, so membership is
	checked on that one page — there is no scan across pages.
	"""
	client = get_client()
	data = client.list_farmer_documents(farmer_id, page=page, page_size=page_size)
	items = data.get("items") if isinstance(data, dict) else None
	row = _find(items or [], attachment_id)
	if row is None:
		frappe.throw(
			_("Document {0} not found for farmer {1}.").format(attachment_id, farmer_id),
			frappe.DoesNotExistError,
		)
	return row, client.get_attachment_content(attachment_id)
