"""Registry intake form by ``form_name``: render, save one section, finalize, and read back.

``FORMS`` maps a ``form_name`` to the DA Services Settings fields that hold its
staff host and register id; the caller sends the ``form_id`` with each render and
save. Adding a registry is one entry here plus those two Settings fields; the
endpoints stay the same. Each call is one staff call, no get_all_registers /
get_all_intake_forms discovery:

- render:          ``POST {domain}/intake-form-metadata/render_intake_form``
- save:            ``POST {domain}/intake-form-data/save_intake_form_submission``
- finalize:        ``POST {domain}/intake-form-data/finalize_intake_form_submission``
- list forms:      ``POST {domain}/intake-form-metadata/get_all_intake_forms``
- search:          ``POST {domain}/register-data/search_in_a_register`` (the Settings register)
- section records: ``POST {domain}/register-data/get_section_records`` (one record's rows on a
                   register of the form: its own row, or its rows of a list section)

Auth is the caller's SSO bearer and ``X-CSRF-Token``, passed to ``post_staff_api`` as
``tokens`` (``access_token`` and ``csrf_token``) and sent as header and cookie (double
submit) to the configured host only. CSRF is never generated.
The POST itself is ``services.utils.post_staff_api``, shared with the other
staff calls.
"""

from __future__ import annotations

from typing import NamedTuple

import frappe
from frappe import _

from da_services.integrations.master import LEVELS
from da_services.services.utils import (
	SETTINGS_DOCTYPE,
	StaffAPIError,
	base_url_from_domain,
	caller_tokens,
	post_staff_api,
	required_setting_value,
)

RENDER_PATH = "/intake-form-metadata/render_intake_form"
SAVE_PATH = "/intake-form-data/save_intake_form_submission"
FINALIZE_PATH = "/intake-form-data/finalize_intake_form_submission"
LIST_FORMS_PATH = "/intake-form-metadata/get_all_intake_forms"
LIST_FORMS_PAGE_SIZE = 100
SEARCH_PATH = "/register-data/search_in_a_register"
SECTION_RECORDS_PATH = "/register-data/get_section_records"
SEARCH_PAGE_SIZE = 50
# ``widget-data-source.service`` of a code list or a place list: the registry's names, and ours.
ATTRIBUTES_SERVICE = "attributes"
GEO_SERVICE = "master-data"
MASTER_DATA_SERVICE = "get_master_data"
# The parent of the top geo level asked for (region), the country.
COUNTRY_CODE = "ET"


class RegistryForm(NamedTuple):
	"""Settings fields of one registry intake form. ``label`` prefixes the Settings labels.

	The form's ``form_id`` is not a Setting: the caller sends it with each render and save.
	"""

	label: str
	domain_field: str
	register_id_field: str


class _Target(NamedTuple):
	name: str
	label: str
	base_url: str
	register_id: str


FORMS: dict[str, RegistryForm] = {
	"livestock": RegistryForm(
		label="Livestock Registry",
		domain_field="livestock_registry_domain",
		register_id_field="livestock_registry_register_id",
	),
	"cropsown": RegistryForm(
		label="Crop Sown Registry",
		domain_field="crop_registry_domain",
		register_id_field="crop_registry_register_id",
	),
}


def list_intake_forms(form_name: str | None) -> list | dict:
	"""The staff ``get_all_intake_forms`` payload of registry ``form_name``, unchanged.

	Sends the Settings ``register_id`` with ``page_size`` 100 and ``filter_by`` ``{}``. The caller
	picks a form's ``form_id`` from it for render and save. Errors as ``render_intake_form``.
	"""
	target = _target(form_name)
	return _post_staff(
		target,
		LIST_FORMS_PATH,
		{"register_id": target.register_id},
		"get_all_intake_forms",
		page_size=LIST_FORMS_PAGE_SIZE,
		filter_by={},
	)


def render_intake_form(form_name: str | None, form_id=None) -> dict:
	"""The staff ``render_intake_form`` payload of form ``form_id`` of registry ``form_name``.

	The payload is returned as it came, except that every ``"service": "attributes"`` data
	source is pointed at ``get_master_data`` (see ``_use_master_data``).
	Returns ``{form_name, register_id, form_id, intake_form}``. Raises
	ValidationError for an unknown ``form_name`` or a missing ``form_id``, and StaffAPIError otherwise:
	``config`` (Settings blank), ``unauthorized`` (no caller token, or staff
	refused it), ``unavailable`` (unreachable / 5xx), ``rejected`` (other 4xx,
	not JSON, or a non-SUCCESS envelope).
	"""
	form_id = _form_id(form_id)
	target = _target(form_name)
	payload = _post_staff(target, RENDER_PATH, {"form_id": form_id}, "render_intake_form")
	_use_master_data(payload)
	return {
		"form_name": target.name,
		"register_id": target.register_id,
		"form_id": form_id,
		"intake_form": payload,
	}


def save_intake_section(
	form_name: str | None,
	*,
	form_id,
	section_id,
	section_register_id,
	section_payload,
	submission_id=None,
) -> dict:
	"""Save one section of the form into a draft; the first save has no ``submission_id``.

	``form_id`` is the caller's; ``register_id`` comes from Settings. Returns the staff save
	payload unchanged (``submission_id``, ``section_payloads`` with each row's
	``internal_record_id``, ...). Errors as ``render_intake_form``.
	"""
	form_id = _form_id(form_id)
	if not isinstance(section_id, str) or not section_id.strip():
		frappe.throw(_("section_id is required."), frappe.ValidationError)
	if not isinstance(section_register_id, str) or not section_register_id.strip():
		frappe.throw(_("section_register_id is required."), frappe.ValidationError)
	if (
		not isinstance(section_payload, list)
		or not section_payload
		or not all(isinstance(row, dict) for row in section_payload)
	):
		frappe.throw(_("section_payload must be a non-empty list of records."), frappe.ValidationError)
	if submission_id is not None and (not isinstance(submission_id, str) or not submission_id.strip()):
		frappe.throw(_("submission_id must be a non-empty string when given."), frappe.ValidationError)
	target = _target(form_name)
	saved = _post_staff(
		target,
		SAVE_PATH,
		{
			"submission_id": submission_id.strip() if submission_id else None,
			"form_id": form_id,
			"register_id": target.register_id,
			"section_id": section_id.strip(),
			"section_register_id": section_register_id.strip(),
			"section_payload": section_payload,
		},
		"save_intake_form_submission",
	)
	return _with_submission_id(saved, target, "save_intake_form_submission")


def finalize_intake_submission(form_name: str | None, *, submission_id) -> dict:
	"""Send a draft for approval (FINAL, PENDING). Returns the staff payload unchanged."""
	if not isinstance(submission_id, str) or not submission_id.strip():
		frappe.throw(_("submission_id is required."), frappe.ValidationError)
	target = _target(form_name)
	finalized = _post_staff(
		target,
		FINALIZE_PATH,
		{"submission_id": submission_id.strip()},
		"finalize_intake_form_submission",
	)
	return _with_submission_id(finalized, target, "finalize_intake_form_submission")


def search_register(form_name: str | None, search_text) -> list:
	"""The records of registry ``form_name``'s Settings register that ``search_text`` finds (a
	Farmer ID, a FAN): the staff ``search_in_a_register`` payload, first 50, as a list.

	ValidationError for a blank or over-long ``search_text``; other errors as ``render_intake_form``.
	"""
	text = search_text.strip() if isinstance(search_text, str) else ""
	if not text or len(text) > 140:
		frappe.throw(_("search_text is required."), frappe.ValidationError)
	target = _target(form_name)
	payload = _post_staff(
		target,
		SEARCH_PATH,
		{"register_id": target.register_id},
		"search_in_a_register",
		page_size=SEARCH_PAGE_SIZE,
		search_text=text,
	)
	return payload if isinstance(payload, list) else []


def section_records(form_name: str | None, *, record_id, section_register_id) -> list:
	"""The rows record ``record_id`` of registry ``form_name``'s Settings register has on register
	``section_register_id``: its own row when that is the Settings register, else its rows of that
	list section (the plans of a crop record). The staff ``get_section_records`` payload, as a list.

	ValidationError for a missing id; other errors as ``render_intake_form``.
	"""
	record = _id(record_id, "record_id")
	section_register = _id(section_register_id, "section_register_id")
	target = _target(form_name)
	payload = _post_staff(
		target,
		SECTION_RECORDS_PATH,
		{
			"subject_register_id": target.register_id,
			"subject_record_id": record,
			"section_register_id": section_register,
		},
		"get_section_records",
	)
	return payload if isinstance(payload, list) else []


def _id(value, name: str) -> str:
	"""A registry id the caller sends, trimmed. ValidationError when missing or over-long."""
	text = value.strip() if isinstance(value, str) else ""
	if not text or len(text) > 140:
		frappe.throw(_("{0} is required.").format(name), frappe.ValidationError)
	return text


def _use_master_data(node, parent_column: str | None = None) -> None:
	"""Point every code list and place list of the form at ``/get_master_data``, in place.

	A code list ``{"service": "attributes", "params": {"attribute_id": X, ...}, ...}`` becomes
	``{"service": "get_master_data", "params": {..., "data_type": "attribute", "attribute_id": X},
	"valueKey": "value_id", ...}``.

	A place list ``{"service": "master-data", "params": {"level_id": "l3"}, ...}`` becomes
	``{"service": "get_master_data", "params": {"data_type": "geo", "field_name": "woreda",
	"parent": <oan-parent-column>}, "labelKey": "name", "valueKey": "id", ...}`` (see
	``_geo_params``). ``parent_column`` is the ``oan-parent-column`` of the widget or column
	whose ``widget-data-source`` this is. A ``master-data`` source without a known ``level_id``
	(the place picker and map widgets), static options and every other key are left as they are.
	"""
	if isinstance(node, dict):
		if node.get("service") == ATTRIBUTES_SERVICE:
			params = dict(node["params"]) if isinstance(node.get("params"), dict) else {}
			attribute_id = params.pop("attribute_id", None)
			params["data_type"] = "attribute"
			if attribute_id is not None:
				params["attribute_id"] = attribute_id
			node.update(service=MASTER_DATA_SERVICE, params=params, valueKey="value_id")
		elif node.get("service") == GEO_SERVICE and (
			params := _geo_params(node.get("params"), parent_column)
		):
			node.update(service=MASTER_DATA_SERVICE, params=params, labelKey="name", valueKey="id")
		for key, value in node.items():
			# Only a widget's own data source gets its oan-parent-column.
			_use_master_data(value, node.get("oan-parent-column") if key == "widget-data-source" else None)
	elif isinstance(node, list):
		for value in node:
			_use_master_data(value)


def _geo_params(params, parent_column: str | None) -> dict | None:
	"""``get_master_data`` params for a registry ``{"level_id": "lN", ...}``; None when it has none.

	``lN`` is Master Data's level N: l1 region, l2 zone, l3 woreda, l4 kebele, and gives
	``field_name``. ``parent`` is ``parent_column``, the ``oan-parent-column`` of the widget (the
	column whose chosen value the frontend sends as the parent); without one, ``ET`` for a
	region and no ``parent`` for the other levels. The other params are kept.
	"""
	if not isinstance(params, dict):
		return None
	level_id = str(params.get("level_id") or "")
	depth = int(level_id[1:]) if level_id[:1] == "l" and level_id[1:].isdigit() else 0
	if not 0 < depth < len(LEVELS):
		return None
	geo = {key: value for key, value in params.items() if key not in ("level_id", "parent")}
	geo.update(data_type="geo", field_name=LEVELS[depth])
	parent = parent_column.strip() if isinstance(parent_column, str) else ""
	if parent or depth == 1:
		geo["parent"] = parent or COUNTRY_CODE
	return geo


def _form_id(form_id) -> str:
	"""The caller's ``form_id`` (the registry's intake form UUID), trimmed. ValidationError when missing."""
	value = form_id.strip() if isinstance(form_id, str) else ""
	if not value or len(value) > 140:
		frappe.throw(_("form_id is required."), frappe.ValidationError)
	return value


def _target(form_name) -> _Target:
	name = form_name.strip().lower() if isinstance(form_name, str) else ""
	form = FORMS.get(name)
	if form is None:
		frappe.throw(
			_("form_name is required and must be one of: {0}.").format(", ".join(FORMS)),
			frappe.ValidationError,
		)
	settings = (
		frappe.db.get_value(
			SETTINGS_DOCTYPE,
			SETTINGS_DOCTYPE,
			[form.domain_field, form.register_id_field],
			as_dict=True,
		)
		or frappe._dict()
	)
	return _Target(
		name=name,
		label=form.label,
		base_url=base_url_from_domain(settings.get(form.domain_field), f"{form.label} Domain"),
		register_id=required_setting_value(settings.get(form.register_id_field), f"{form.label} Register ID"),
	)


def _with_submission_id(payload, target: _Target, action: str) -> dict:
	if not isinstance(payload, dict) or not payload.get("submission_id"):
		raise StaffAPIError(f"{target.label} {action} did not return a submission_id")
	return payload


def _post_staff(target: _Target, path: str, request_payload: dict, action: str, **pagination):
	"""One staff-envelope POST with the caller's session; returns ``response_payload``.

	``pagination`` (``page_size``, ``filter_by``, ``search_text``) is passed to ``post_staff_api``.
	"""
	action = f"{action} on {target.label}"
	return post_staff_api(
		f"{target.base_url}{path}",
		request_payload,
		tokens=caller_tokens(action),
		action=action,
		**pagination,
	)
