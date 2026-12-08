"""Registry intake form by ``form_name``: render, save one section, finalize.

``FORMS`` maps a ``form_name`` to the DA Services Settings fields that hold its
staff host, register id and form id. Adding a registry is one entry here plus
those three Settings fields; the endpoints stay the same. Each call is one
staff call with the Settings ids, no get_all_registers / get_all_intake_forms
discovery:

- render:          ``POST {domain}/intake-form-metadata/render_intake_form``
- save:            ``POST {domain}/intake-form-data/save_intake_form_submission``
- finalize:        ``POST {domain}/intake-form-data/finalize_intake_form_submission``

Auth is the caller's SSO bearer and ``X-CSRF-Token``, forwarded as header and
cookie (double submit) to the configured host only. CSRF is never generated.
The POST itself is ``services.utils.post_staff_api``, shared with the other
staff calls.
"""

from __future__ import annotations

from typing import NamedTuple

import frappe
from frappe import _

from da_services.services.utils import (
	SETTINGS_DOCTYPE,
	StaffAPIError,
	base_url_from_domain,
	post_staff_api,
	required_setting_value,
)

RENDER_PATH = "/intake-form-metadata/render_intake_form"
SAVE_PATH = "/intake-form-data/save_intake_form_submission"
FINALIZE_PATH = "/intake-form-data/finalize_intake_form_submission"


class RegistryForm(NamedTuple):
	"""Settings fields of one registry intake form. ``label`` prefixes the Settings labels."""

	label: str
	domain_field: str
	register_id_field: str
	form_id_field: str


class _Target(NamedTuple):
	name: str
	label: str
	base_url: str
	register_id: str
	form_id: str


FORMS: dict[str, RegistryForm] = {
	"livestock": RegistryForm(
		label="Livestock Registry",
		domain_field="livestock_registry_domain",
		register_id_field="livestock_registry_register_id",
		form_id_field="livestock_registry_form_register_id",
	),
}


def render_intake_form(form_name: str | None) -> dict:
	"""The staff ``render_intake_form`` payload of one registry form, unchanged.

	Returns ``{form_name, register_id, form_id, intake_form}``. Raises
	ValidationError for an unknown ``form_name`` and StaffAPIError otherwise:
	``config`` (Settings blank), ``unauthorized`` (no caller token, or staff
	refused it), ``unavailable`` (unreachable / 5xx), ``rejected`` (other 4xx,
	not JSON, or a non-SUCCESS envelope).
	"""
	target = _target(form_name)
	payload = _post_staff(target, RENDER_PATH, {"form_id": target.form_id}, "render_intake_form")
	return {
		"form_name": target.name,
		"register_id": target.register_id,
		"form_id": target.form_id,
		"intake_form": payload,
	}


def save_intake_section(
	form_name: str | None,
	*,
	section_id,
	section_register_id,
	section_payload,
	submission_id=None,
) -> dict:
	"""Save one section of the form into a draft; the first save has no ``submission_id``.

	``form_id`` and ``register_id`` come from Settings. Returns the staff save
	payload unchanged (``submission_id``, ``section_payloads`` with each row's
	``internal_record_id``, ...). Errors as ``render_intake_form``.
	"""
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
			"form_id": target.form_id,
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
			[form.domain_field, form.register_id_field, form.form_id_field],
			as_dict=True,
		)
		or frappe._dict()
	)
	return _Target(
		name=name,
		label=form.label,
		base_url=base_url_from_domain(settings.get(form.domain_field), f"{form.label} Domain"),
		register_id=required_setting_value(settings.get(form.register_id_field), f"{form.label} Register ID"),
		form_id=required_setting_value(settings.get(form.form_id_field), f"{form.label} Form Register ID"),
	)


def _with_submission_id(payload, target: _Target, action: str) -> dict:
	if not isinstance(payload, dict) or not payload.get("submission_id"):
		raise StaffAPIError(f"{target.label} {action} did not return a submission_id")
	return payload


def _post_staff(target: _Target, path: str, request_payload: dict, action: str):
	"""One staff-envelope POST with the caller's session; returns ``response_payload``."""
	return post_staff_api(
		f"{target.base_url}{path}",
		request_payload,
		headers={
			"Authorization": frappe.get_request_header("Authorization"),
			"X-CSRF-Token": frappe.get_request_header("X-CSRF-Token"),
		},
		action=f"{action} on {target.label}",
	)
