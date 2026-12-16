"""REST routing for DA Services — registers @route handlers into Frappe's API_URL_MAP."""

import threading

import frappe
import frappe.api
from oan_auth_service.api.middleware import register_namespace
from oan_auth_service.api.router import (
	NAMESPACE,
	_exempt_paths,
	_rules,
	prefixed,
)
from oan_auth_service.api.router import (
	ensure_routes_registered as ensure_auth_routes,
)
from oan_auth_service.api.utils import handle_api_errors, success_response

ROUTES_REGISTERED = False
REGISTRATION_LOCK = threading.Lock()

root_route = prefixed("/api/v1")

# Shared gateway prefix; auth stays on /api/v1/auth/*.
PREFIX = "/api/v1/da-services"
route = prefixed(PREFIX)


@root_route("/da-services/health", methods=("GET",), allow_guest=True, summary="DA Services health check")
@frappe.whitelist(allow_guest=True)
@handle_api_errors
def get_health():
	return success_response(
		data={
			"status": "healthy",
			"service": "da_services",
			"api_version": "v1",
		}
	)


def ensure_routes_registered() -> None:
	global ROUTES_REGISTERED
	if ROUTES_REGISTERED:
		return

	with REGISTRATION_LOCK:
		if ROUTES_REGISTERED:
			return
		register_endpoint_modules()
		ROUTES_REGISTERED = True


def register_endpoint_modules() -> None:
	# Import here (not at module top): v1 modules import ``route`` from this file,
	# so ``route`` must exist first, and importing ``route`` alone must not load every API.
	from da_services.api import middleware
	from da_services.api.v1 import (
		advisors,
		agent_import,
		agents,
		assignments,
		attendance_punches,
		beneficiary,
		broadcasts,
		charts,
		credit,
		crop_sown,
		da,
		dashboard,
		documents,
		experts,
		farmer_assignments,
		farmer_links,
		farmers,
		farmers_update,
		gatherings,
		grievance,
		knowledge_base_articles,
		knowledge_base_categories,
		knowledge_base_videos,
		livestock,
		master,
		me,
		notifications,
		password_reset,
		profile_self,
		rbac,
		registries,
		registry_intake_form,
		sso,
		surveys,
		visits,
		workflow,
	)

	ensure_auth_routes()

	for rule in _rules:
		if rule not in frappe.api.API_URL_MAP._rules:
			frappe.api.API_URL_MAP.add(rule.empty())

	register_namespace(prefix=NAMESPACE, exempt_paths=sorted(_exempt_paths))
