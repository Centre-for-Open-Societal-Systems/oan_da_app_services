"""v1: Registry metadata read through DA Services (DA-272).

GET /api/v1/da-services/registries/{registry}/registers

Only ``farmer`` is wired today. The ids come from the registry itself
(get_all_registers) and are cached.
"""

from __future__ import annotations

import frappe
from frappe import _, _lt
from oan_auth_service.api.utils import error_response, handle_api_errors, success_response

from da_services.api.router import route
from da_services.integrations.farmer_registry import get_farmer_registry_client, intake
from da_services.integrations.farmer_registry.client import (
	FarmerRegistryClientError,
	FarmerRegistryServerError,
)
from da_services.services import constants as C

REGISTRIES = ("farmer",)
_UNAVAILABLE = _lt("Farmer Registry is unavailable. Try again shortly.")

# Fields of a register row worth showing; the rest is registry tuning.
_REGISTER_FIELDS = (
	"register_id",
	"register_mnemonic",
	"register_description",
	"register_subject",
	"master_register_mnemonic",
	"has_data",
	"dedup_is_enabled",
	"functional_id_generation_required",
)


def _check_registry(registry: str) -> None:
	if (registry or "").lower() not in REGISTRIES:
		frappe.throw(
			_("Unknown registry {0}. Supported: {1}.").format(registry, ", ".join(REGISTRIES)),
			frappe.DoesNotExistError,
		)


@route("/registries/<registry>/registers", methods=("GET",), summary="List a registry's registers")
@frappe.whitelist()
@handle_api_errors
def list_registers(registry: str):
	"""Registers of a registry with their ids (register-metadata/get_all_registers).

	Example: the Farmer Registry answers Farmer, Household, HouseholdMember,
	FarmerPhone, Land, Crop, Livestock, FarmInputs, MembershipDetails, Score.
	The ids are what every other registry call keys on; cached for an hour.
	"""
	_check_registry(registry)
	client = get_farmer_registry_client()
	try:
		rows = intake.load_registers(client)
	except FarmerRegistryClientError as exc:
		frappe.throw(str(exc), frappe.ValidationError)
	except FarmerRegistryServerError:
		frappe.response["http_status_code"] = 503
		return error_response(str(_UNAVAILABLE), "SERVICE_UNAVAILABLE")
	registers = [{k: row.get(k) for k in _REGISTER_FIELDS} for row in rows if isinstance(row, dict)]
	return success_response(
		data={"registry": registry.lower(), "registers": registers, "total": len(registers)}
	)
