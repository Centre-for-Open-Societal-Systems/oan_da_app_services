"""Central dashboard chart feeders (Confluence Dashboard APIs contract).

``GET /api/v1/da-services/charts/visits`` returns a raw JSON array of aggregate
rows — not ``success_response`` / ``{status,data}``. The route needs a bearer token whose user may
read DA Visit (its DocPerms, among them the "DA Dashboard Viewer" role), as A2C and Grievance guard their charts.
"""

from __future__ import annotations

import frappe
from oan_auth_service.api.utils import require_permission

from da_services.api.router import route
from da_services.services import charts_visits


def _query(*names: str) -> dict:
	form = frappe.local.form_dict or {}
	return {n: form.get(n) for n in names}


@route(
	"/charts/visits",
	methods=("GET",),
	summary="Visit KPI aggregate for central dashboard (raw JSON array)",
)
@frappe.whitelist()
@require_permission("DA Visit", "read")
def visits_chart(**_kwargs):
	"""Feeder for BFF chart id ``visits``.

	Query: region, zone, woreda, kebele, from, to, da_id, visit_type, status, groupBy.
	Empty / all geo = no filter. Default date range = current calendar month.
	Does not use ``handle_api_errors`` so the body stays a bare array.
	"""
	q = _query(
		"region",
		"zone",
		"woreda",
		"kebele",
		"from",
		"to",
		"da_id",
		"visit_type",
		"status",
		"groupBy",
	)
	return charts_visits.aggregate_visits(
		region=q["region"],
		zone=q["zone"],
		woreda=q["woreda"],
		kebele=q["kebele"],
		from_date=q["from"],
		to_date=q["to"],
		da_id=q["da_id"],
		visit_type=q["visit_type"],
		status=q["status"],
		group_by=q["groupBy"],
	)
