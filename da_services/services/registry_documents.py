"""Common document view: ``document_id`` → short-lived URL.

Pluggable by ``registry`` query key:

- ``da`` — DA Registry ``get_documents`` (presigned URL from the registry)
- ``da-services`` — Garage blob on a ``DA Broadcast Attachment`` (DA Storage Settings), or the
  criteria document of a ``Beneficiary Segment`` when ``document_id`` is a segment id
"""

from __future__ import annotations

import frappe
from frappe import _

from da_services.integrations.da_registry.client import (
	DARegistryError,
	DARegistryUnavailable,
)
from da_services.integrations.da_registry.client import (
	get_client as get_da_registry_client,
)
from da_services.services import storage

SUPPORTED = frozenset({"da", "da-services"})
REGISTRY_DA_SERVICES = "da-services"


def document_link(*, document_id: str, registry: str) -> dict:
	"""Return ``{document_id, url, registry}``. ``registry`` is required (no default)."""
	document_id = (document_id or "").strip()
	if not document_id:
		frappe.throw(_("document_id is required."), frappe.ValidationError)
	registry = (registry or "").strip().lower()
	if not registry:
		frappe.throw(_("registry is required."), frappe.ValidationError)
	if registry not in SUPPORTED:
		frappe.throw(
			_("Unsupported registry: {0}. Supported: {1}.").format(registry, ", ".join(sorted(SUPPORTED))),
			frappe.ValidationError,
		)
	if registry == REGISTRY_DA_SERVICES:
		return _da_services_document_link(document_id)
	return _da_document_link(document_id)


def _da_document_link(document_id: str) -> dict:
	client = get_da_registry_client()
	try:
		links = client.document_links([document_id])
	except DARegistryUnavailable:
		frappe.throw(_("The DA Registry is unavailable. Try again shortly."), frappe.ValidationError)
	except DARegistryError as exc:
		frappe.throw(_("The DA Registry refused the request: {0}").format(exc), frappe.ValidationError)
	url = links.get(document_id)
	if not url:
		raise frappe.DoesNotExistError(_("Document {0} was not found.").format(document_id))
	return {"document_id": document_id, "url": url, "registry": "da"}


def _da_services_document_link(document_id: str) -> dict:
	"""Resolve a DA Broadcast Attachment child row to a short-lived Garage URL."""
	row = frappe.db.get_value(
		"DA Broadcast Attachment",
		document_id,
		["name", "file", "parent", "parenttype"],
		as_dict=True,
	)
	if not row and frappe.db.exists("Beneficiary Segment", document_id):
		return _beneficiary_segment_document_link(document_id)
	if not row or row.parenttype != "DA Broadcast" or not row.parent:
		raise frappe.DoesNotExistError(_("Document {0} was not found.").format(document_id))
	# DocPerm on the parent broadcast (same grant as reading the send record).
	frappe.get_doc("DA Broadcast", row.parent)
	pointer = (row.file or "").strip()
	if not storage.is_s3_uri(pointer):
		raise frappe.DoesNotExistError(_("Document {0} was not found.").format(document_id))
	url = storage.presigned_url(pointer)
	if not url:
		frappe.throw(
			_("Document {0} could not be opened from storage.").format(document_id),
			frappe.ValidationError,
		)
	return {"document_id": document_id, "url": url, "registry": REGISTRY_DA_SERVICES}


def _beneficiary_segment_document_link(segment: str) -> dict:
	"""The criteria document of a Beneficiary Segment, for whoever may read the segment."""
	frappe.has_permission("Beneficiary Segment", "read", doc=segment, throw=True)
	pointer = frappe.db.get_value("Beneficiary Segment", segment, "criteria_document")
	url = storage.presigned_url(pointer) if storage.is_s3_uri(pointer) else None
	if not url:
		raise frappe.DoesNotExistError(_("Document {0} was not found.").format(segment))
	return {"document_id": segment, "url": url, "registry": REGISTRY_DA_SERVICES}
