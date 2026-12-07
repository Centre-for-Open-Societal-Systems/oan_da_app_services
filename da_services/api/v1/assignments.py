"""v1 agent assignments (docs/api-da-screens.md 1.1, 2.2; DA-37, DA-38).

GET  /api/v1/da-services/assignments?region=&zone=&woreda=&kebele=&limit=&start=
GET  /api/v1/da-services/assignments/coverage?woreda=
POST /api/v1/da-services/assignments  {user, kebele, region, zone, woreda, effective_date, reason, client_op_id}

A Supervisor lists and assigns within their Woreda; an Executive reads their Region.
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.utils import getdate
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import request_fields
from da_services.integrations.da_registry.client import DARegistryContractPending, DARegistryUnavailable
from da_services.services import assignments as svc
from da_services.services import constants as C
from da_services.services.hierarchy_farmer_count import farmers_by_location
from da_services.utils.permissions import require_permission

_REGISTRY_DOWN = (DARegistryUnavailable, DARegistryContractPending)


def _registry_unavailable(exc: Exception):
	"""503, not 400/500: the caller did nothing wrong and may retry."""
	frappe.response["http_status_code"] = 503
	return error_response(
		_("The DA Registry is unavailable ({0}). Try again shortly.").format(exc.__class__.__name__),
		"SERVICE_UNAVAILABLE",
	)


def _multi(value) -> list[str]:
	"""A multi-select filter: a list, a JSON array string, or a comma-separated string."""
	if value in (None, ""):
		return []
	if isinstance(value, str):
		value = value.strip()
		if value.startswith("["):
			try:
				value = json.loads(value)
			except ValueError:
				frappe.throw(
					_("Filter must be a JSON array or a comma-separated list."), frappe.ValidationError
				)
		else:
			value = value.split(",")
	if not isinstance(value, (list, tuple)):
		value = [value]
	return [str(v).strip() for v in value if v not in (None, "") and str(v).strip()]


def _full_names(users: set[str]) -> dict[str, str]:
	users = {u for u in users if u}
	if not users:
		return {}
	return {
		u.name: u.full_name or u.name
		for u in frappe.get_all("User", filters={"name": ("in", list(users))}, fields=["name", "full_name"])
	}


_ROW_FIELDS = [
	"name",
	"da_id",
	"user",
	"region",
	"woreda",
	"kebele",
	"state",
	"effective_date",
	"geofence_result",
	"owner",
]


def _to_row(r, names: dict[str, str], farmers: int = 0) -> dict:
	"""One DA Kebele Assignment in the shape both GET and POST return. ``farmers``: the DA
	Kebele farmer count of its Kebele, else Woreda, else Region (``farmers_by_location``)."""
	return {
		"da_id": (r.da_id or "").upper() or None,
		"agent": names.get(r.user),
		"region": r.region,
		"woreda": r.woreda,
		"kebele": r.kebele,
		"farmers": farmers,
		"status": "Active",
		"assignment_status": r.state,
		"assignment_id": r.name,
		"effective_date": r.effective_date,
		"geofence": r.geofence_result,
		"geofence_reason": None,
		"mode": "Automatic",
		"assigned_by": names.get(r.owner),
		"flagged": None,
	}


@route("/assignments", methods=("GET",), summary="Agent assignment list")
@frappe.whitelist()
@handle_api_errors
def list_assignments(**kwargs):
	"""GET /assignments?region=&zone=&woreda=&kebele=&limit=&start=

	Each area filter is optional and multi-select (list, JSON array or comma-separated).
	"""
	require_permission("DA Kebele Assignment", "read")
	q = request_fields(kwargs, "region", "zone", "woreda", "kebele", "limit", "start")
	limit = int(q.get("limit") or 50)
	start = int(q.get("start") or 0)

	filters = {}
	for field in ("region", "zone", "woreda", "kebele"):
		values = _multi(q.get(field))
		if values:
			filters[field] = ("in", values)

	rows = frappe.get_list(
		"DA Kebele Assignment",
		filters=filters,
		fields=_ROW_FIELDS,
		order_by="modified desc",
		limit_start=start,
		limit_page_length=limit,
	)
	# Same permission-aware query as the page, counted rather than fetched. order_by="" drops the
	# DocType's default ORDER BY effective_date, which PostgreSQL refuses next to COUNT(*).
	total = frappe.get_list(
		"DA Kebele Assignment", filters=filters, fields=[{"COUNT": "*", "as": "total"}], order_by=""
	)[0].total

	names = _full_names({r.user for r in rows} | {r.owner for r in rows})
	data = [_to_row(r, names, n) for r, n in zip(rows, farmers_by_location(rows), strict=True)]
	return success_response(data=data, meta={"total": total})


@route("/assignments/coverage", methods=("GET",), summary="Kebele coverage for a Woreda")
@frappe.whitelist()
@handle_api_errors
def coverage(**kwargs):
	require_permission("DA Kebele Assignment", "read")
	q = request_fields(kwargs, "woreda")
	try:
		return success_response(data=svc.coverage(woreda=q.get("woreda")))
	except _REGISTRY_DOWN as exc:
		return _registry_unavailable(exc)


@route("/assignments", methods=("POST",), status=201, summary="Assign or reassign a DA to a Kebele")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def assign(**kwargs):
	require_permission("DA Kebele Assignment", "create")
	b = request_fields(
		kwargs,
		"user",
		"kebele",
		"region",
		"zone",
		"woreda",
		"effective_date",
		"reason",
		"client_op_id",
	)
	if not b.get("user") or not b.get("kebele"):
		frappe.throw(_("user and kebele are required."), frappe.ValidationError)

	doc = frappe.new_doc("DA Kebele Assignment")
	doc.user = b.get("user")
	doc.kebele = b.get("kebele")
	doc.state = "Proposed"  # a decision to review; it is not in force until it becomes Effective
	doc.mode = "Automatic"
	doc.region = b.get("region")
	doc.zone = b.get("zone")
	doc.woreda = b.get("woreda")
	doc.effective_date = getdate(b.get("effective_date")) if b.get("effective_date") else getdate()
	doc.reason = b.get("reason")
	doc.client_op_id = b.get("client_op_id")
	doc.insert()

	data = _to_row(doc, _full_names({doc.user, doc.owner}), farmers_by_location([doc])[0])
	return success_response(data=data, message="Assignment proposed")
