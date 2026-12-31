"""v1: Farmer profile and listing APIs (DA-40, DA-39).

GET /api/v1/da-services/farmers                (Farmer Registry search_in_a_register)
GET /api/v1/da-services/farmers/{internal_id}/details        (Farmer Registry get_subject_record)
GET /api/v1/da-services/farmers/{internal_id}/land_details   (Farmer Registry get_tab_records, Lands tab)
GET /api/v1/da-services/farmers/{id}/profile
GET /api/v1/da-services/farmers/{id}/visits
GET /api/v1/da-services/farmers/{id}/advisory       (questions and answers of Advisory visits)
GET /api/v1/da-services/farmers/{id}/attachments    (all visit documents of the farmer, any scope)
GET /api/v1/da-services/farmers/{id}/attachments/{attachment_id}/view  (open one inline from Garage)
GET /api/v1/da-services/farmers/{id}/permissions
GET /api/v1/da-services/farmers/{id}/plots
GET /api/v1/da-services/farmers/{id}/photo          (signed link, read fresh)
GET /api/v1/da-services/farmers/{id}/change-requests   (DA-272)

DA-39: Adds pending action state (system-derived chip) to farmer list.

Scope selector:
- Development Agent: My linked farmers only
- Supervisor/Woreda: All farmers in their Woreda
- Executive/Regional: All farmers in their Region (read-only)
- OAN Administrator: All farmers

Contract: docs/api-da-screens.md §2.2, §2.3
"""

from __future__ import annotations

import frappe
from frappe import _, _lt
from frappe.utils import cint, get_time
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response
from werkzeug.wrappers import Response

from da_services.api.router import route
from da_services.api.v1.common import request_fields
from da_services.api.v1.master import _positive_int
from da_services.integrations import da_farmer_registry
from da_services.integrations.farmer_registry import get_farmer_registry_client
from da_services.integrations.farmer_registry.client import (
	FarmerRegistryClientError,
	FarmerRegistryServerError,
)
from da_services.services import constants as C
from da_services.services import farmers
from da_services.services import visits as visit_svc
from da_services.services.utils import StaffAPIError, apply_geo_user_permissions, caller_tokens

_REGISTRY_UNAVAILABLE = _lt("Farmer Registry is unavailable. Try again shortly.")

# GET /farmers lists active farmers unless ``filter_by.record_status`` asks for others.
_DEFAULT_RECORD_STATUS = {"in": ["ACTIVE"]}
# ``record_status`` "ALL" (also ``{"eq": "ALL"}`` or ``{"in": ["ALL", ...]}``): no status filter is sent.
_ALL_RECORD_STATUSES = "ALL"


def _with_record_status(filter_by: dict) -> dict:
	"""``filter_by`` with its ``record_status`` as the registry is to get it.

	- missing or empty: ACTIVE only (``{"in": ["ACTIVE"]}``);
	- "ALL", in any of its forms: left out, so the registry applies no status filter;
	- anything else (``{"in": ["INACTIVE", "ARCHIVED"]}``): sent as asked.
	"""
	out = dict(filter_by)
	asked = out.get("record_status")
	values = asked.get("eq", asked.get("in")) if isinstance(asked, dict) else asked
	values = values if isinstance(values, list | tuple) else [values]
	values = [str(v).strip() for v in values if v is not None and str(v).strip()]
	if not values:
		out["record_status"] = dict(_DEFAULT_RECORD_STATUS)
	elif any(v.upper() == _ALL_RECORD_STATUSES for v in values):
		out.pop("record_status", None)
	return out


@route("/farmers", methods=("GET",), summary="Search the Farmer Registry register")
@frappe.whitelist()
@handle_api_errors
def list_farmers(**kwargs):
	"""One page of the Farmer Registry register (``search_in_a_register``).

	Query (or JSON body): ``current_page`` (default 1), ``page_size`` (default 100, at most
	1000), ``filter_by`` (an object, e.g. ``{"first_name": {"eq": "test"}}``; a JSON string
	on a GET) and ``search_text``. They are sent to the registry as its
	``pagination_request`` with the same keys. The geo keys of ``filter_by`` are filled in
	or checked from the caller's User Permissions (``apply_geo_user_permissions``).

	``filter_by.record_status`` defaults to ACTIVE (``{"in": ["ACTIVE"]}``). ``"ALL"`` (or
	``{"eq": "ALL"}``) lists every status: no ``record_status`` is sent to the registry then.

	The registry is ``farmer_registry_domain`` of DA Services Settings, the register is
	``farmer_registry_form_register_id``, and the caller's own ``Authorization`` bearer and
	``X-CSRF-Token`` are forwarded to it.

	Returns the registry's ``response_payload`` as ``data`` and its ``pagination_response``
	as ``meta``, both with the registry's own keys.
	"""
	b = request_fields(
		kwargs, "current_page", "page_size", "filter_by", "search_text", json_keys=("filter_by",)
	)
	current_page = _positive_int(b.get("current_page"), "current_page", default=1)
	page_size = _positive_int(
		b.get("page_size"),
		"page_size",
		default=da_farmer_registry.DEFAULT_PAGE_SIZE,
		maximum=da_farmer_registry.MAX_PAGE_SIZE,
	)
	filter_by = b.get("filter_by") or {}
	if not isinstance(filter_by, dict):
		frappe.throw(_("filter_by must be an object."), frappe.ValidationError)
	filter_by = _with_record_status(apply_geo_user_permissions(filter_by))
	search_text = str(b.get("search_text") or "").strip()
	try:
		tokens = caller_tokens("search the Farmer Registry")
		client = da_farmer_registry.client_from_settings(tokens.access_token, tokens.csrf_token)
		payload, pagination = client.search_in_a_register(
			current_page=current_page, page_size=page_size, filter_by=filter_by, search_text=search_text
		)
	except (da_farmer_registry.FarmerRegistryError, StaffAPIError) as exc:
		return _registry_failure(exc, "Farmer Registry search failed")

	return success_response(data=payload, meta=pagination)


@route(
	"/farmers/<internal_id>/details",
	methods=("GET",),
	summary="Get a farmer's record from the Farmer Registry",
)
@frappe.whitelist()
@handle_api_errors
def get_farmer_details(internal_id: str):
	"""A farmer's record, straight from the Farmer Registry (``get_subject_record``).

	``internal_id`` is the farmer's ``internal_record_id`` (the id GET /farmers returns with
	each row). The registry, the register and the forwarded tokens are those of GET /farmers.

	Returns the registry's ``response_payload`` as ``data``, with the registry's own keys.
	404 when the registry has no such record.
	"""
	internal_id = _internal_id(internal_id)
	try:
		tokens = caller_tokens("read a farmer")
		payload = da_farmer_registry.client_from_settings(
			tokens.access_token, tokens.csrf_token
		).get_subject_record(internal_id)
	except (da_farmer_registry.FarmerRegistryError, StaffAPIError) as exc:
		return _registry_failure(exc, "Farmer Registry get_subject_record failed")
	if not payload:
		frappe.throw(_("Farmer {0} not found.").format(internal_id), frappe.DoesNotExistError)
	return success_response(data=payload)


@route(
	"/farmers/<internal_id>/land_details",
	methods=("GET",),
	summary="Get a farmer's land records from the Farmer Registry",
)
@frappe.whitelist()
@handle_api_errors
def get_farmer_land_details(internal_id: str):
	"""A farmer's land records, straight from the Farmer Registry (``get_tab_records`` of
	the Lands tab).

	``internal_id`` is the farmer's ``internal_record_id``. The registry, the register and
	the forwarded tokens are those of GET /farmers.

	Returns the registry's ``response_payload`` as ``data`` and its ``pagination_response``
	as ``meta``, both with the registry's own keys. A farmer with no land has no records.
	"""
	internal_id = _internal_id(internal_id)
	try:
		tokens = caller_tokens("read a farmer's land")
		payload, pagination = da_farmer_registry.client_from_settings(
			tokens.access_token, tokens.csrf_token
		).get_tab_records(internal_id, da_farmer_registry.LAND_TAB_ID)
	except (da_farmer_registry.FarmerRegistryError, StaffAPIError) as exc:
		return _registry_failure(exc, "Farmer Registry get_tab_records failed")
	return success_response(data=payload or [], meta=pagination)


def _internal_id(internal_id: str) -> str:
	internal_id = (internal_id or "").strip()
	if not internal_id:
		frappe.throw(_("internal_id is required."), frappe.ValidationError)
	return internal_id


def _registry_failure(exc: da_farmer_registry.FarmerRegistryError | StaffAPIError, title: str):
	"""The error answer for a failed registry call: a stable message and status per kind."""
	status, code = _SEARCH_ERRORS.get(exc.kind, _SEARCH_ERRORS["rejected"])
	# The message can name internal hosts; log it, return a stable one.
	frappe.log_error(title=title, message=f"{exc.kind}: {exc}")
	frappe.response["http_status_code"] = status
	return error_response(str(_(_SEARCH_MESSAGES.get(exc.kind, _SEARCH_MESSAGES["rejected"]))), code)


# kind -> (HTTP status, error code)
_SEARCH_ERRORS = {
	"config": (500, "FARMER_REGISTRY_NOT_CONFIGURED"),
	# The registry refused the caller's token: no access to it, not a signed-out session.
	"unauthorized": (403, "FARMER_REGISTRY_ACCESS_DENIED"),
	"unavailable": (503, "SERVICE_UNAVAILABLE"),
	"rejected": (502, "BAD_GATEWAY"),
}
_SEARCH_MESSAGES = {
	"config": "Farmer Registry is not configured.",
	"unauthorized": "Farmer Registry access is not there. Contact Admin.",
	"unavailable": "Farmer Registry is unavailable. Try again shortly.",
	"rejected": "Farmer Registry could not complete the request.",
}


@route(
	"/farmers/<farmer_id>/change-requests",
	methods=("GET",),
	summary="List change requests raised on a farmer in the registry",
)
@frappe.whitelist()
@handle_api_errors
def get_farmer_change_requests(farmer_id: str, status=None, tab=None):
	"""Change requests the Farmer Registry holds for this farmer (DA-272).

	Every PATCH /farmers/{id} becomes a registry change request that a Woreda
	officer approves; this shows where each one stands. Staff-portal edits on
	the same farmer appear here too.

	Query parameters:
	- status: PENDING | APPROVED | REJECTED (all when omitted)
	- tab: farmer | location | household | land | crop | livestock (all when omitted)

	Returns:
	    {"farmer_id", "total", "change_requests": [
	        {"change_request_id", "status", "tab_id", "section_id", "source",
	         "created_by", "created_at", "approved_by", "approved_at",
	         "verifications_required", "verifications_done"}]}

	404 when the farmer does not exist, 403 when outside the caller's scope.
	"""
	if not farmer_id:
		frappe.throw(_("Farmer ID is required."), frappe.ValidationError)
	status = (status or frappe.form_dict.get("status") or "").strip().upper() or None
	tab = (tab or frappe.form_dict.get("tab") or "").strip().lower() or None
	if status and status not in ("PENDING", "APPROVED", "REJECTED"):
		frappe.throw(_("status must be PENDING, APPROVED or REJECTED."), frappe.ValidationError)

	try:
		data = farmers.get_farmer_change_requests(farmer_id, status=status, tab=tab)
	except FarmerRegistryClientError as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except FarmerRegistryServerError:
		frappe.response["http_status_code"] = 503
		return error_response(str(_REGISTRY_UNAVAILABLE), "SERVICE_UNAVAILABLE")
	return success_response(data=data)


@route("/farmers/<farmer_id>/profile", methods=("GET",), summary="Get farmer profile")
@frappe.whitelist()
@handle_api_errors
def get_farmer_profile(farmer_id: str):
	"""Get complete farmer profile (DA-40 profile screen).

	Combines:
	- Farmer Registry data (identity, contact, location, demographics, etc.)
	- DA Visit history (last visit, pending actions)
	- Edit permissions (can_edit flag)

	Args:
	    farmer_id: Farmer Registry internal_record_id

	Returns:
	    {
	        "success": true,
	        "data": {
	            "farmer_id": "...",
	            "reg_id": "FR-xxxxx",
	            "name": "...",
	            "kebele": "...",
	            "verification_state": null,
	            "pending_actions": 3,
	            "phone": "...",
	            "email": "...",
	            "household_size": 5,
	            "total_land_area": 2.5,
	            "land_ownership": "OWNER",
	            "primary_crop": null,
	            "registration_date": "...",
	            "last_visit_date": "...",
	            "last_visit_outcome": "...",
	            "can_edit": true,
	            "is_linked": true
	        }
	    }

	Raises:
	    DoesNotExistError: Farmer not found
	    PermissionError: Farmer not in scope
	"""

	if not farmer_id or not isinstance(farmer_id, str):
		frappe.throw(_("Farmer ID is required."), frappe.ValidationError)

	# The path may carry the Farmer-ID people see (FR-…); the registry wants the internal id.
	profile = farmers.get_farmer_profile(farmers.resolve_farmer_id(farmer_id))
	return success_response(data=profile)


@route("/farmers/<farmer_id>/visits", methods=("GET",), summary="Get farmer visit history")
@frappe.whitelist()
@handle_api_errors
def get_farmer_visits(farmer_id: str, limit=None, start=None):
	"""Get visit history for a farmer (DA-40 Visit History tab).

	Args:
	    farmer_id: Farmer Registry internal_record_id
	    limit: Page size (default 50)
	    start: Offset (default 0)

	Returns:
	    {
	        "success": true,
	        "data": {
	            "visits": [
	                {
	                    "name": "DA-VIS-...",
	                    "scheduled_date": "YYYY-MM-DD",
	                    "scheduled_time": "HH:MM:SS",
	                    "physical_status": "Physical Visit Complete",
	                    "visit_type": "Crop Survey",
	                    "outcome": "...",
	                    "da_id": "..."
	                }
	            ],
	            "total": 15
	        }
	    }

	Raises:
	    DoesNotExistError: Farmer not found
	    PermissionError: Farmer not in scope
	"""

	if not farmer_id:
		frappe.throw(_("Farmer ID is required."), frappe.ValidationError)

	# Scope check: Ensure farmer is in user's scope before showing visits
	# This prevents a DA from reading another DA's farmer visits
	farmer_id = farmers.resolve_farmer_id(farmer_id)
	farmers.get_farmer_profile(farmer_id)

	# Validate pagination
	try:
		limit = cint(limit or frappe.form_dict.get("limit") or 50)
		start = cint(start or frappe.form_dict.get("start") or 0)
	except ValueError, TypeError:
		frappe.throw(_("Pagination parameters must be integers."), frappe.ValidationError)

	# Get visits
	visits = frappe.get_all(
		"DA Visit",
		filters={"farmer_id": farmer_id},
		fields=[
			"name",
			"farmer_id",
			"scheduled_date",
			"scheduled_time",
			"physical_status",
			"visit_type",
			"outcome",
			"da_id",
			"completed_at",
		],
		order_by="scheduled_date desc, scheduled_time desc",
		limit=limit,
		start=start,
	)
	for visit in visits:
		if visit.scheduled_time:
			visit.scheduled_time = get_time(visit.scheduled_time).strftime("%H:%M:%S")

	total = frappe.db.count("DA Visit", {"farmer_id": farmer_id})

	return success_response(
		data={
			"visits": visits,
			"total": total,
		}
	)


@route("/farmers/<farmer_id>/advisory", methods=("GET",), summary="Get farmer advisory questions and answers")
@frappe.whitelist()
@handle_api_errors
def get_farmer_advisory(farmer_id: str, limit=None, start=None):
	"""Questions and answers of a farmer's Advisory visits (farmer profile, Advisory tab).

	One row per question, newest first; each row carries ``question``, ``answer``,
	``creation`` and ``modified``. Every Advisory Q&A of the farmer is returned, with no
	permission or scope filter.
	"""
	farmer_id = (farmer_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	limit = cint(limit or 50)
	start = cint(start or 0)
	rows = visit_svc.list_farmer_advisory(farmer_id, limit=limit, start=start)
	return success_response(data=rows, meta={"total": len(rows), "limit": limit, "start": start})


@route(
	"/farmers/<farmer_id>/attachments",
	methods=("GET",),
	summary="List all visit documents of a farmer (any scope)",
)
@frappe.whitelist()
@handle_api_errors
def get_farmer_attachments(farmer_id: str, limit=None, start=None):
	"""All visit documents of a farmer, newest first (farmer profile).

	Every document on any of the farmer's visits is returned, whoever planned the
	visit and whatever the caller's kebele or role: no visit permission or scope
	filter (same contract as Advisory). Each row has ``id``, ``name``, ``visit_id``,
	and ``file`` as an ``s3://`` Garage pointer.
	"""
	farmer_id = (farmer_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	limit = cint(limit or 50)
	start = cint(start or 0)
	rows = visit_svc.list_farmer_attachments(farmer_id, limit=limit, start=start)
	return success_response(data=rows, meta={"total": len(rows), "limit": limit, "start": start})


@route(
	"/farmers/<farmer_id>/attachments/<attachment_id>/view",
	methods=("GET",),
	summary="Open one farmer visit document inline (any scope)",
)
@frappe.whitelist()
@handle_api_errors
def view_farmer_attachment(farmer_id: str, attachment_id: str):
	"""The file itself, not JSON. Always inline for in-app viewing (Garage bytes only)."""
	farmer_id = (farmer_id or "").strip()
	if not farmer_id:
		frappe.throw(_("farmer_id is required."), frappe.ValidationError)
	row, content, mime_type = visit_svc.read_farmer_attachment(farmer_id, attachment_id)
	response = Response(content, mimetype=mime_type)
	response.headers.add("Content-Disposition", "inline", filename=row["name"])
	response.headers["Cache-Control"] = "private, no-store"
	response.headers["X-Content-Type-Options"] = "nosniff"
	frappe.response["type"] = "download"
	return response


@route("/farmers/<farmer_id>/permissions", methods=("GET",), summary="Check farmer edit permissions")
@frappe.whitelist()
@handle_api_errors
def check_farmer_permissions(farmer_id: str):
	"""Check if user can edit this farmer (DA-41 permission check).

	Used by frontend to show/hide Edit button and validate actions.

	Args:
	    farmer_id: Farmer Registry internal_record_id

	Returns:
	    {
	        "success": true,
	        "data": {
	            "can_edit": true,
	            "reason": null,
	            "is_linked": true,
	            "link_type": "Automatic"
	        }
	    }
	"""

	if not farmer_id:
		frappe.throw(_("Farmer ID is required."), frappe.ValidationError)

	permissions = farmers.check_farmer_edit_permissions(farmers.resolve_farmer_id(farmer_id))
	return success_response(data=permissions)


@route("/farmers/<farmer_id>/plots", methods=("GET",), summary="Get farmer land plots")
@frappe.whitelist()
@handle_api_errors
def get_farmer_plots(farmer_id: str):
	"""Get land plots for a farmer (DA-40 Holdings tab).

	Args:
	    farmer_id: Farmer Registry internal_record_id

	Returns:
	    {
	        "success": true,
	        "data": {
	            "plots": [
	                {
	                    "plot_id": "...",
	                    "land_kebele": "...",
	                    "area_in_hectare": 2.5,
	                    "land_ownership_type": "OWNER",
	                    "soil_fertility": "Good",
	                    "current_land_use": "CROP_PRODUCTION",
	                    "certificate_provided": true
	                }
	            ]
	        }
	    }

	Raises:
	    DoesNotExistError: Farmer not found
	    PermissionError: Farmer not in scope
	"""

	if not farmer_id:
		frappe.throw(_("Farmer ID is required."), frappe.ValidationError)

	# Scope check: Ensure farmer is in user's scope before showing plots
	farmer_id = farmers.resolve_farmer_id(farmer_id)
	farmers.get_farmer_profile(farmer_id)

	# Get plots from Farmer Registry
	client = get_farmer_registry_client()
	plots = client.get_farmer_plots(farmer_id)

	return success_response(
		data={
			"plots": [plot.dict() for plot in plots],
		}
	)


@route("/farmers/<farmer_id>/photo", methods=("GET",), summary="Get the farmer's record photo")
@frappe.whitelist()
@handle_api_errors
def get_farmer_photo(farmer_id: str):
	"""The farmer's photo from the Farmer Registry record.

	The registry hands out a signed link that expires (about an hour), so it is
	read fresh on every call rather than kept with the cached profile. The link
	is usable straight in an <img>; ask again once it expires.

	Returns:
	    {"photo_url": "https://…" | null, "document_id": "…" | null}

	Raises:
	    DoesNotExistError: Farmer not found
	    PermissionError: Farmer not in scope
	"""

	if not farmer_id:
		frappe.throw(_("Farmer ID is required."), frappe.ValidationError)

	farmer_id = farmers.resolve_farmer_id(farmer_id)
	farmers.get_farmer_profile(farmer_id)

	photo = get_farmer_registry_client().get_farmer_photo(farmer_id) or {}
	return success_response(data={"photo_url": photo.get("url"), "document_id": photo.get("document_id")})
