"""v1 DA dashboard (docs/api-da-screens.md 2.1, DA-198 / DA-373).

GET /api/v1/da-services/dashboard/summary?from=&to=
  [&da_id=][&woreda=&kebele=&status=&agents=&q=&limit=&start=]
GET /api/v1/da-services/dashboard/geography-breakdown?level=woreda|kebele
  [&region=&zone=&woreda=&search=&sort_by=&sort_order=&limit=&start=]
GET /api/v1/da-services/dashboard/today?date=YYYY-MM-DD

Role comes from the access token (the session user), not from the client:

- Development Agent → agent tiles (visits / tasks / sync); ``da_id`` ignored.
- Supervisor / Admin with no ``da_id`` → woreda programme health + kebele filters.
- Officer with ``da_id`` → that DA's agent tiles (must be in scope).
- Today: items = visits + gatherings + tasks via scoped ``get_list`` (no query ``da_id``).
- Geography breakdown: required ``level`` selects row shape; visibility via ``get_list``.
"""

from __future__ import annotations

import frappe
from oan_auth_service.api.utils import handle_api_errors, success_response

from da_services.api.router import route
from da_services.services import dashboard as svc


def _query(*names: str) -> dict:
	# `from` is a Python keyword, so query parameters are read from the request, not kwargs.
	form = frappe.local.form_dict or {}
	return {n: form.get(n) for n in names}


@route(
	"/dashboard/summary",
	methods=("GET",),
	summary="Dashboard summary (agent tiles or Supervisor woreda health by role)",
)
@frappe.whitelist()
@handle_api_errors
def summary(**_kwargs):
	q = _query("from", "to", "da_id", "woreda", "kebele", "status", "agents", "q", "limit", "start")
	return success_response(
		data=svc.summary(
			from_date=q["from"],
			to_date=q["to"],
			da_id=q["da_id"],
			woreda=q["woreda"],
			kebele=q["kebele"],
			status=q["status"],
			agents=q["agents"],
			q=q["q"],
			limit=q["limit"],
			start=q["start"],
		)
	)


@route(
	"/dashboard/geography-breakdown",
	methods=("GET",),
	summary="Geography breakdown by level (woreda or kebele codes)",
)
@frappe.whitelist()
@handle_api_errors
def geography_breakdown(limit=50, start=0, **_kwargs):
	"""``limit`` / ``start`` default here (50 / 0); FE may override via query string."""
	q = _query(
		"level",
		"region",
		"zone",
		"woreda",
		"search",
		"sort_by",
		"sort_order",
	)
	return success_response(
		data=svc.geography_breakdown(
			level=q["level"],
			region=q["region"],
			zone=q["zone"],
			woreda=q["woreda"],
			search=q["search"],
			sort_by=q["sort_by"],
			sort_order=q["sort_order"],
			limit=limit,
			start=start,
		)
	)


@route(
	"/dashboard/today",
	methods=("GET",),
	summary="Today's Plan: visits, gatherings, and tasks for one day (scoped get_list)",
)
@frappe.whitelist()
@handle_api_errors
def today(**_kwargs):
	q = _query("date")
	return success_response(data=svc.today(date=q["date"]))
