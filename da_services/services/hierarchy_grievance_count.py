"""Standing grievance counts from the Grievance charts API, per DA Kebele.

For each active DA Kebele (but the Not Assigned placeholder), ``grievance_count`` is the
number of grievances the Grievance Service's pre-computed rollup holds for that kebele
code. One ``GET /v1/charts/grvByAdminLevel?level=kebele`` call returns all kebele-level
counts; the response is mapped to DA Kebele records by code. Kebeles absent from the
chart have no cases: their count is set to 0.

No DA Hierarchy roll-up: the woreda total is computed at read time (geography-breakdown)
as the sum of its child Kebele counts.

Login: the Master Data Sync account of DA Services Settings signs in through
``sync_account_login`` (as the farmer count sync). Its ``access_token`` goes to the
Grievance client. When the Grievance Service refuses the token (401), the account logs
in again once.

Daily on the long queue (``sync_grievance_counts_scheduled``), or by hand::

    bench --site <site> execute \
        da_services.services.hierarchy_grievance_count.sync_grievance_counts
"""

from __future__ import annotations

import frappe

from da_services.integrations.grievance.client import (
	GrievanceServiceError,
	GrievanceServiceUnavailable,
	client_with_token,
)
from da_services.integrations.sso import SSOLoginError
from da_services.services import constants as C
from da_services.services import utils

KEBELE = "DA Kebele"


class GrievanceSyncError(Exception):
	"""The run could not start (settings or login); nothing was changed."""


def _fetch_kebele_counts(*, login=None, token_client_factory=client_with_token) -> dict[str, int]:
	"""One charts call → ``{kebele_code: count}`` for every kebele with cases.

	Re-authenticates once on 401.
	"""
	client = None
	for attempt in (1, 2):
		if client is None:
			settings = frappe.get_cached_doc(utils.SETTINGS_DOCTYPE)
			try:
				result = utils.sync_account_login(
					also_required={"Grievance Base URL": settings.get("grievance_base_url")},
					login=login,
				)
			except utils.StaffAPIError as exc:
				raise GrievanceSyncError(f"{exc} for the grievance count sync") from exc
			client = token_client_factory(result.access_token)

		try:
			rows = client.get_admin_level_chart(level="kebele")
			break
		except GrievanceServiceUnavailable:
			raise
		except GrievanceServiceError as exc:
			if attempt == 2:
				raise
			msg = str(exc).lower()
			if "unauthorized" in msg or "401" in msg:
				client = None
			else:
				raise

	return {
		row["code"]: int(row.get("count") or 0)
		for row in rows
		if isinstance(row, dict) and row.get("level") == "kebele" and row.get("code")
	}


def sync_kebele_grievance_counts(
	chart_counts: dict[str, int] | None = None,
	*,
	login=None,
	token_client_factory=client_with_token,
) -> dict:
	"""Set ``grievance_count`` on every active DA Kebele but Not Assigned.

	Returns ``{"updated", "unchanged", "unmatched_upstream"}``.
	"""
	if chart_counts is None:
		chart_counts = _fetch_kebele_counts(login=login, token_client_factory=token_client_factory)

	kebeles = frappe.get_all(
		KEBELE,
		filters={"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
		fields=["name", "grievance_count"],
		limit_page_length=0,
	)
	da_codes = {k.name for k in kebeles}
	unmatched = sum(1 for code in chart_counts if code not in da_codes)

	counts = {"updated": 0, "unchanged": 0, "unmatched_upstream": unmatched}
	for kebele in kebeles:
		grievances = chart_counts.get(kebele.name, 0)
		if kebele.grievance_count == grievances:
			counts["unchanged"] += 1
			continue
		frappe.db.set_value(KEBELE, kebele.name, "grievance_count", grievances, update_modified=False)
		counts["updated"] += 1
	return counts


def sync_grievance_counts(
	chart_counts: dict[str, int] | None = None,
	*,
	login=None,
	token_client_factory=client_with_token,
) -> dict:
	"""Sync standing grievance totals on every active DA Kebele.

	Returns ``{"kebeles": {...}}``. Raises GrievanceSyncError or SSOLoginError,
	with nothing changed, when the account cannot sign in.
	"""
	kebeles = sync_kebele_grievance_counts(
		chart_counts, login=login, token_client_factory=token_client_factory
	)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return {"kebeles": kebeles}


def sync_grievance_counts_scheduled() -> None:
	"""Scheduler entry point. Logs the error, and fails the job, when the run could not start."""
	try:
		counts = sync_grievance_counts()
	except GrievanceSyncError, SSOLoginError:
		frappe.log_error(title="DA Kebele grievance count sync skipped")
		frappe.throw("DA Kebele grievance count sync skipped")
	frappe.logger("da_services").info({"hierarchy_grievance_count": counts})
