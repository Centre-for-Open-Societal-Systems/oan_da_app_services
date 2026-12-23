"""v1: Development Agent listing API (DA-226).

GET /api/v1/da-services/agents

Scope-aware DA listing with filters and search:
- Development Agent: Sees only self
- Supervisor: All DAs in their Woreda
- Executive: All DAs in their Region
- Administrator: All DAs

Contract: DA-226 specification
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.api.v1.common import request_fields, truthy
from da_services.services import constants as C
from da_services.services import da_service

# Valid enum values for filters
VALID_ACTIVE_STATUSES = frozenset(C.ACTIVE_STATUSES)
VALID_APPROVAL_STATUSES = frozenset(C.APPROVAL_STATUSES)
VALID_FAYDA_STATUSES = frozenset({"Verified", "Pending", "Mismatch"})

# Filters with a fixed set of values, checked before the service runs. Approval status is matched as given:
# the registry may use values beyond C.APPROVAL_STATUSES, and the facets only offer values it returned.
# Education tier and specialisation are Master Data codes (DA_EDUCATION_LEVEL, DA_SPECIALISATION), matched
# as given too: the facets offer the codes the registry returned.
ENUM_FILTERS = {
	"active_status": VALID_ACTIVE_STATUSES,
	"fayda_status": VALID_FAYDA_STATUSES,
}


def _parse_filters(given: dict, fields: tuple[str, ...] = da_service.FILTER_FIELDS) -> dict:
	"""The list filters (of fields) from the call or the query string, each one value or several
	(comma-separated).

	Raises ValidationError for a value outside an enum filter's set.
	"""
	filters = {}
	for field in fields:
		value = given.get(field) or frappe.form_dict.get(field)
		values = da_service.split_values(value)
		valid = ENUM_FILTERS.get(field)
		for v in values if valid else ():
			if v not in valid:
				frappe.throw(
					_("Invalid {0}: {1}. Valid values: {2}").format(field, v, ", ".join(sorted(valid))),
					frappe.ValidationError,
				)
		if values:
			filters[field] = values
	return filters


def _parse_page(limit, start) -> tuple[int, int]:
	"""limit (default 50, 1..500) and start (default 0) from the call or the query string."""
	try:
		limit = cint(limit or frappe.form_dict.get("limit") or 50)
		start = cint(start or frappe.form_dict.get("start") or 0)
	except ValueError, TypeError:
		frappe.throw(
			_("Invalid pagination parameters: limit and start must be integers."), frappe.ValidationError
		)

	# Validate limit bounds
	if limit < 1:
		limit = 50
	if limit > 500:
		limit = 500
	if start < 0:
		start = 0
	return limit, start


@route("/agents", methods=("GET",), summary="List Development Agents with RBAC scope")
@frappe.whitelist()
@handle_api_errors
def list_agents(
	woreda=None,
	kebele=None,
	region=None,
	fayda_status=None,
	active_status=None,
	education_tier=None,
	approval_status=None,
	specialisation=None,
	search=None,
	limit=None,
	start=None,
):
	"""List Development Agents visible to the user with scope enforcement (DA-226).

	Scope selector, from the caller's DA RBAC grants:
	- Region / Zone / Woreda grants: the DAs in those areas
	- No area granted: only the caller's own DA record

	Query parameters:
	- woreda: Filter by woreda code (e.g., "ET04-W01")
	- kebele: Filter by kebele code (e.g., "ET04-W01-K03")
	- region: Filter by region code (e.g., "ET04")
	- fayda_status: Filter by Fayda verification status (Verified, Pending, Mismatch)
	- active_status: Filter by active status (Active, On-leave, Separated)
	- education_tier: Filter by education tier (a DA_EDUCATION_LEVEL code, e.g. DIPLOMA)
	- approval_status: Filter by registry approval status (e.g. Published)
	- specialisation: Filter by specialisation (a DA_SPECIALISATION code, e.g. CROP_PRODUCTION)
	- search: Search by DA-ID or full name (case-insensitive partial match)
	- limit: Page size (default 50, max 500)
	- start: Offset for pagination (default 0)

	Each agent has "user": the portal User bound to the DA record (User.username), or null.
	Survey templates in Selected mode take these as assignedUsers.

	Every filter takes one value or several, comma-separated ("ET04-W01,ET03-W02"); a DA matches
	any of them. "unassigned" matches a DA with no area at that level (e.g. no Kebele).

	Returns:
	    {
	        "success": true,
	        "data": {
	            "agents": [
	                {
	                    "da_id": "DA-000001",
	                    "full_name": "Abebe Kebede",
	                    "active_status": "Active",
	                    "approval_status": "Published",
	                    "region": "ET04",
	                    "zone": "ET04-Z01",
	                    "woreda": "ET04-W01",
	                    "kebele": "ET04-W01-K03",
	                    "education_tier": "DIPLOMA",
	                    "fayda_status": "Verified",
	                    "phone": "+251911000001",
	                    "specialisation": "CROP_PRODUCTION",
	                    "joined_at": "2019-09-01",
	                    "farmer_count": 128,
	                    "user": "da@example.com"
	                }
	            ],
	            "total": 42,
	            "page": {"limit": 50, "start": 0},
	            "facets": {
	                "region": [{"value": "ET04", "label": "Oromia", "count": 30}],
	                "woreda": [...], "kebele": [...], "active_status": [...],
	                "education_tier": [...], "fayda_status": [...], "approval_status": [...]
	            }
	        }
	    }

	Errors:
	- 403: Permission denied (user lacks DA read roles)
	- 400: Validation error (invalid filter values)
	"""

	# Parse filters (validated) and pagination
	filters = _parse_filters(
		{
			"woreda": woreda,
			"kebele": kebele,
			"region": region,
			"fayda_status": fayda_status,
			"active_status": active_status,
			"education_tier": education_tier,
			"approval_status": approval_status,
			"specialisation": specialisation,
		}
	)
	search = search or frappe.form_dict.get("search")
	limit, start = _parse_page(limit, start)

	# Call service layer
	result = da_service.search_agents(search=search, limit=limit, start=start, **filters)

	return success_response(
		data={
			"agents": result["agents"],
			"total": result["total"],
			"page": {"limit": limit, "start": start},
			"facets": result["facets"],
		}
	)


@route(
	"/agents/my-team", methods=("GET",), summary="List the Development Agents of the signed-in user's team"
)
@frappe.whitelist()
@handle_api_errors
def list_my_team(
	woreda=None,
	kebele=None,
	region=None,
	fayda_status=None,
	specialisation=None,
	search=None,
	limit=None,
	start=None,
):
	"""List the Development Agents of the signed-in user's team, from the DA Hierarchy.

	Team selector (the DA Hierarchy: who reports to whom):
	- Admin (OAN Administrator / System Manager / Administrator): every DA ("all")
	- Supervisor: every DA in their Woreda ("woreda"); the Woreda comes from their DA
	  Hierarchy node, else their DA Woreda User Permissions
	- someone else with people under them (e.g. an Executive): their reports, at every level
	  ("reports")
	- a DA (nobody under them): the DAs under their boss, them included ("peers"), or just
	  themselves with no boss ("self")
	- no DA Hierarchy node: an empty list ("none")

	Every team is read from the DA Hierarchy alone, with no DA Registry call. A DA is a node
	with a user and a designation whose DA Position has Is Development Agent ticked (none
	ticked: an empty list). DA-ID comes from User.username; Fayda ID, Specialisation
	(a code), phone (mobile_number), position (designation), the area codes and Farmer Count
	from the node; area names from the geo masters. fayda_status is not on the node, so it is
	null.

	Query parameters (each filter: one value or several, comma-separated; a DA matches any of them):
	- region / woreda / kebele: Narrow within the team (codes; "unassigned" = no area at that level)
	- fayda_status: Filter by Fayda status (Verified, Pending, Mismatch)
	- specialisation: Filter by specialisation (a DA_SPECIALISATION code, e.g. CROP_PRODUCTION)
	- search: Search by DA-ID or full name (case-insensitive partial match)
	- limit: Page size (default 50, max 500)
	- start: Offset for pagination (default 0)

	Returns:
	    {
	        "success": true,
	        "data": {
	            "team": "reports",
	            "root": {"name": "sup@x", "user": "sup@x", "full_name": "...", "designation": "...",
	                     "region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": null,
	                     "is_group": true},
	            "agents": [
	                {
	                    "da_id": "DA-000001",
	                    "full_name": "Abebe Kebede",
	                    "woreda": "ET04-W01",
	                    "kebele": "ET04-W01-K03",
	                    "check_in": "08:51:00",
	                    "check_out": null,
	                    "farmer_count": 124,
	                    ...
	                }
	            ],
	            "total": 2,
	            "page": {"limit": 50, "start": 0},
	            "facets": {
	                "region": [{"value": "ET04", "label": "Oromia", "count": 2}],
	                "woreda": [...], "kebele": [...], "fayda_status": [...], "specialisation": [...]
	            }
	        }
	    }

	root is the DA Hierarchy node the team hangs from (the caller, the caller's boss for "peers",
	or the root); null for "none". areas: the Woreda codes for "woreda", else []. reports_to is
	the caller's boss (their parent DA Hierarchy node, same shape as root); null at the top of
	the tree or with no node.

	Each agent also carries check_in / check_out for the site day (no date parameter): the first
	Punch In and last Punch Out of today from DA Attendance Punch, joined on the agent's user;
	"HH:MM:SS" or null when the DA has not punched today (or has no bound User).

	Each agent also carries farmer_count: the farmer_count of the agent's DA Hierarchy node (the
	Farmer Registry's farmers at the node's location, set daily); null when the agent has no
	bound User or no DA Hierarchy node.

	active_status, education_tier and approval_status are left out of this list: not on each agent,
	not in the facets, and not accepted as filters (GET /agents still has them).

	Errors:
	- 401: Not signed in
	- 400: Validation error (invalid filter values)
	"""

	# Parse filters (validated) and pagination
	filters = _parse_filters(
		{
			"woreda": woreda,
			"kebele": kebele,
			"region": region,
			"fayda_status": fayda_status,
			"specialisation": specialisation,
		},
		fields=da_service.TEAM_FILTER_FIELDS,
	)
	search = search or frappe.form_dict.get("search")
	limit, start = _parse_page(limit, start)

	# Call service layer
	result = da_service.list_my_team(search=search, limit=limit, start=start, **filters)

	return success_response(
		data={
			"team": result["team"],
			"root": result["root"],
			"areas": result["areas"],
			"reports_to": result["reports_to"],
			"agents": result["agents"],
			"total": result["total"],
			"page": {"limit": limit, "start": start},
			"facets": result["facets"],
		}
	)


@route(
	"/agents/my-team/tree",
	methods=("GET",),
	summary="The signed-in user's team as a tree, from the DA Hierarchy",
)
@frappe.whitelist()
@handle_api_errors
def my_team_tree():
	"""The signed-in user's team as a tree (who reports to whom), from the DA Hierarchy.

	The tree hangs from the same node as GET /agents/my-team: the root for an Admin, the caller
	for someone with people under them, the caller's boss for a DA.

	Returns:
	    {
	        "success": true,
	        "data": {
	            "team": "reports",
	            "tree": {
	                "name": "sup@x", "user": "sup@x", "full_name": "...", "designation": "...",
	                "region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": null,
	                "is_group": true, "da_id": null,
	                "reports": [
	                    {"name": "da1@x", "user": "da1@x", "full_name": "...", "da_id": "DA-000001",
	                     "is_group": false, "reports": [], ...}
	                ]
	            }
	        }
	    }

	tree is null when the caller has no DA Hierarchy node ("none").

	Errors:
	- 401: Not signed in
	"""
	return success_response(data=da_service.my_team_tree())


# ---------------------------------------------------------------- DA Hierarchy list

HIERARCHY = "DA Hierarchy"
# Filters that take one value or several (comma-separated or a list), matched exactly.
DA_AGENT_FILTERS = ("region", "zone", "woreda", "kebele", "specialisation", "user", "da_id")
DA_AGENT_FIELDS = (
	"name",
	"user",
	"full_name",
	"da_id",
	"designation",
	"region",
	"zone",
	"woreda",
	"kebele",
	"specialisation",
	"fayda_id",
	"mobile_number",
	"farmer_count",
	"parent_da_hierarchy",
	"is_group",
	"status",
	"reports_to",
)
# /da-agents ``status``: one node status, or "all" for both. Default Active.
DA_AGENT_STATUSES = ("Active", "Inactive", "all")


def _filter_values(field: str, value) -> list[str]:
	"""A /da-agents filter: a list of strings, or one string; None or empty is no filter."""
	if value in (None, "", []):
		return []
	if isinstance(value, str):
		value = [value]
	if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
		frappe.throw(_("{0} must be a list of strings.").format(field), frappe.ValidationError)
	return [v.strip() for v in value if v.strip()]


@route("/da-agents", methods=("POST",), summary="DA Hierarchy nodes with filters, search and pages")
@frappe.whitelist(methods=["POST"])
@handle_api_errors
def list_da_agents(**kwargs):
	"""The DA Hierarchy nodes the caller may read (``frappe.get_list``: DocPerm and User
	Permissions), without the root "All DA Hierarchy", ordered by full name. Only Development
	Agents: nodes whose ``designation`` is an active DA Position with Is Development Agent ticked
	(none: an empty list).

	JSON body (every key optional)::

	    {
	        "region": ["ET04", "ET05"],
	        "zone": [...],
	        "woreda": [...],
	        "kebele": [...],
	        "specialisation": [...],
	        "user": [...],
	        "da_id": [...],
	        "search": "abebe",
	        "status": "Active",
	        "limit": 20,
	        "start": 0,
	        "include_attendance": true,
	    }

	- region, zone, woreda, kebele, specialisation, user, da_id: a list of values (a single
	  string is one value), matched exactly
	- search: part of the DA-ID or full name
	- status: ``Active`` (default), ``Inactive``, or ``all`` for both; a node's status comes from
	  its DA Registry record
	- limit: page size (default 50, at most 500); start: offset (default 0)
	- include_attendance: true adds ``check_in`` / ``check_out`` to each row: the first Punch In
	  and last Punch Out of today on DA Attendance Punch, joined on the row's ``user``
	  (``HH:MM:SS`` or null), as GET /agents/my-team

	Returns the nodes as ``data``, with ``meta``: ``count`` (rows on this page), ``limit``, ``start``
	and ``total`` (rows matching the filters).
	"""
	from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT

	body = request_fields(
		kwargs, *DA_AGENT_FILTERS, "search", "status", "limit", "start", "include_attendance"
	)
	positions = da_service.development_agent_positions()
	filters: dict = {"name": ("!=", ROOT), "designation": ("in", positions)}
	status = body.get("status") or "Active"
	if status not in DA_AGENT_STATUSES:
		frappe.throw(
			_("status must be one of {0}.").format(", ".join(DA_AGENT_STATUSES)), frappe.ValidationError
		)
	if status != "all":
		filters["status"] = status
	for field in DA_AGENT_FILTERS:
		values = _filter_values(field, body.get(field))
		if values:
			filters[field] = ("in", values)
	search = body.get("search")
	if search is not None and not isinstance(search, str):
		frappe.throw(_("search must be a string."), frappe.ValidationError)
	search = (search or "").strip()
	or_filters = {"da_id": ("like", f"%{search}%"), "full_name": ("like", f"%{search}%")} if search else None
	limit, start = _parse_page(body.get("limit"), body.get("start"))
	if not positions:  # "in" with no values: nobody is a Development Agent
		return success_response(data=[], meta={"count": 0, "limit": limit, "start": start, "total": 0})

	agents = frappe.get_list(
		HIERARCHY,
		filters=filters,
		or_filters=or_filters,
		fields=list(DA_AGENT_FIELDS),
		order_by="full_name asc, name asc",
		offset=start,
		limit=limit,
	)
	if truthy(body.get("include_attendance")):
		da_service.add_today_punches(agents)
	# The same permission-aware query, counted. order_by="" drops the default ORDER BY, which
	# PostgreSQL refuses next to COUNT(*).
	total = frappe.get_list(
		HIERARCHY,
		filters=filters,
		or_filters=or_filters,
		fields=[{"COUNT": "*", "as": "total"}],
		order_by="",
	)[0].total
	return success_response(
		data=agents, meta={"count": len(agents), "limit": limit, "start": start, "total": total}
	)
