"""v1 Farmer Assignments: the Assign Farmer form.

POST /api/v1/da-services/farmer-assignments    Assign a farmer to an agent
GET  /api/v1/da-services/farmer-assignments    List Farmer Assignments
"""

from __future__ import annotations

import frappe
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.agents import _parse_page
from da_services.api.v1.common import request_fields
from da_services.services import farmer_assignments as svc


@route("/farmer-assignments", methods=("POST",), status=201, summary="Assign a farmer to a Development Agent")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def create_farmer_assignment(**kwargs):
	"""Assign a farmer to a Development Agent posted to the farmer's Kebele.

	Request body:
		{
			"region": "ET01", "zone": "ET0101", "woreda": "ET010101", "kebele": "ET01010101",
			"da_id": "DA-000001",            // or "agent": "<User id>"
			"farmer_id": "38ef1bcb-...",      // Farmer Registry internal_record_id
			"farmer_name": "Aster Mulugeta"   // optional
		}

	Response (201):
		{"id": "FA-2026-0000001", "region": ..., "zone": ..., "woreda": ..., "kebele": ...,
		 "agent": "da1@x", "da_id": "DA-000001", "agent_name": "...", "farmer_id": "...",
		 "farmer_name": "...", "assigned_by": "sup@x", "assigned_at": "2026-12-03 15:00:00"}

	Errors:
		400: a required field is missing; the geo values are not one chain; the agent is not
		     posted to the Kebele (Effective DA Kebele Assignment); unknown DA-ID or geo code
		403: no create permission, or a geo value outside the caller's User Permissions
		409: the farmer is already assigned to that agent
	"""
	body = request_fields(
		kwargs, "region", "zone", "woreda", "kebele", "agent", "da_id", "farmer_id", "farmer_name"
	)
	data = svc.create_farmer_assignment(body)
	return success_response(data=data, message="Farmer assigned successfully")


@route("/farmer-assignments", methods=("GET",), summary="List Farmer Assignments")
@frappe.whitelist()
@handle_api_errors
def list_farmer_assignments(**kwargs):
	"""The Farmer Assignments the caller may read (DocPerm read and User Permissions), newest
	first.

	Query: region, zone, woreda, kebele, agent, da_id, farmer_id (exact match); search (farmer
	name / ID, agent name or DA-ID, partial); limit (default 50, at most 500); start (default 0).

	Response:
		{"data": {"assignments": [{...as POST...}], "total": 12, "page": {"limit": 50, "start": 0}}}
	"""
	query = request_fields(kwargs, *svc.FILTERS, "search", "limit", "start")
	limit, start = _parse_page(query.pop("limit"), query.pop("start"))
	result = svc.list_farmer_assignments(limit=limit, start=start, **query)
	return success_response(data={**result, "page": {"limit": limit, "start": start}})
