"""Common registry document view: ``document_id`` → short-lived presigned URL.

Pluggable by ``registry`` query key. Only ``da`` (DA Registry) is implemented;
other keys fail closed until their clients are wired.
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

SUPPORTED = frozenset({"da"})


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
