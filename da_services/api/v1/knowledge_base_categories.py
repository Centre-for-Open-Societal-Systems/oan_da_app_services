"""REST API for KB Category.

GET   /api/v1/da-services/knowledge-base/categories
POST  /api/v1/da-services/knowledge-base/categories
PATCH /api/v1/da-services/knowledge-base/categories/<category_id>

`category_id` is the auto-generated document name (KB-CAT-#####). `category_name`
is the unique display label. Create requires `category_name`; other fields optional.
Update is keyed by path `category_id`.
"""

from __future__ import annotations

import frappe
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.integrations.knowledge_base import common

DOCTYPE = "KB Category"
BASE = "/knowledge-base/categories"
SCALARS = ("category_name", "category_name_am", "color", "sort_order", "enabled")


def _full(doc) -> dict:
	return {"category_id": doc.name, **{f: doc.get(f) for f in SCALARS}}


@route(f"{BASE}", methods=("GET",), summary="List knowledge-base categories")
@frappe.whitelist()
@handle_api_errors
def list_categories():
	common.read_ctx(DOCTYPE)
	rows = frappe.get_all(
		DOCTYPE,
		filters={"enabled": 1},
		fields=["name", "category_name", "category_name_am", "color", "sort_order"],
		order_by="sort_order asc, category_name asc",
	)
	data = [
		{
			"category_id": r.name,
			"category_name": r.category_name,
			"category_name_am": r.category_name_am,
			"color": r.color,
			"sort_order": r.sort_order,
		}
		for r in rows
	]
	return success_response(data=data, meta={"count": len(data)})


@route(f"{BASE}", methods=("POST",), status=201, summary="Create a knowledge-base category")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def create_category(**kwargs):
	common.write_ctx(DOCTYPE)
	data = common.request_body(kwargs)
	doc = frappe.new_doc(DOCTYPE)
	common.apply_fields(doc, data, SCALARS, {})
	doc.insert()
	return success_response(data=_full(doc), message="Category created")


@route(f"{BASE}/<category_id>", methods=("PATCH",), summary="Update a knowledge-base category")
@frappe.whitelist(methods=["PATCH", "POST"])
@handle_api_errors
def update_category(category_id: str, **kwargs):
	common.write_ctx(DOCTYPE)
	data = common.request_body(kwargs)
	data.pop("category_id", None)
	if not frappe.db.exists(DOCTYPE, category_id):
		common.not_found(DOCTYPE, category_id)
	doc = frappe.get_doc(DOCTYPE, category_id)
	common.apply_fields(doc, data, SCALARS, {})
	doc.save()
	return success_response(data=_full(doc), message="Category updated")
