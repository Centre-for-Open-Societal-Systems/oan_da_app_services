"""Registry intake form by ``form_name``: render, save one section, finalize, and read what the register holds.

``FORMS`` maps a ``form_name`` to the DA Services Settings fields that hold its
staff host, register id and form id. Adding a registry is one entry here plus
those three Settings fields; the endpoints stay the same. Each call is one
staff call with the Settings ids, no get_all_registers / get_all_intake_forms
discovery:

- render:          ``POST {domain}/intake-form-metadata/render_intake_form``
- save:            ``POST {domain}/intake-form-data/save_intake_form_submission``
- finalize:        ``POST {domain}/intake-form-data/finalize_intake_form_submission``
- search:          ``POST {domain}/register-data/search_in_a_register``
- section records: ``POST {domain}/register-data/get_section_records``

Auth is the caller's SSO bearer and ``X-CSRF-Token``, forwarded as header and
cookie (double submit) to the configured host only. CSRF is never generated.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

import frappe
import requests
from frappe import _

from da_services.integrations.staff_api.transport import http_failure, staff_envelope
from da_services.services.utils import (
	SETTINGS_DOCTYPE,
	StaffAPIError,
	base_url_from_domain,
	required_setting_value,
)

RENDER_PATH = "/intake-form-metadata/render_intake_form"
SAVE_PATH = "/intake-form-data/save_intake_form_submission"
FINALIZE_PATH = "/intake-form-data/finalize_intake_form_submission"
SEARCH_PATH = "/register-data/search_in_a_register"
SECTION_RECORDS_PATH = "/register-data/get_section_records"
_SENDER_APP = "OAN_REGISTRY_API_TEST"
_TIMEOUT_SECONDS = 30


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
	refused it), ``unavailable`` (unreachable / 5xx / not JSON), ``rejected``
	(other 4xx or a non-SUCCESS envelope).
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


def search_register(form_name: str | None, *, search_text) -> list:
	"""The first page (100 rows) of the form's own register that matches ``search_text``.

	The register is the Settings ``register_id``. Returns the staff payload unchanged: search
	hits carry ``internal_record_id`` and ``display_fields``, not the full row; read a hit's row
	with ``get_section_records``. The staff search is a text search, so the caller keeps only
	the hits it meant. Errors as ``render_intake_form``.
	"""
	if not isinstance(search_text, str) or not search_text.strip():
		frappe.throw(_("search_text is required."), frappe.ValidationError)
	target = _target(form_name)
	payload = _post_staff(
		target,
		SEARCH_PATH,
		{"register_id": target.register_id},
		"search_in_a_register",
		search_text=search_text.strip(),
	)
	return payload if isinstance(payload, list) else []


def get_section_records(form_name: str | None, *, subject_record_id, section_register_id) -> list:
	"""The rows one record of the form's own register has on a register of the form.

	``subject_record_id`` is the record's ``internal_record_id`` (from ``search_register``).
	``section_register_id`` is the register of a section of the rendered form: the form's own
	register gives the record itself, a list section's register gives the rows linked to it.
	Returns the staff payload unchanged. Errors as ``render_intake_form``.
	"""
	if not isinstance(subject_record_id, str) or not subject_record_id.strip():
		frappe.throw(_("subject_record_id is required."), frappe.ValidationError)
	if not isinstance(section_register_id, str) or not section_register_id.strip():
		frappe.throw(_("section_register_id is required."), frappe.ValidationError)
	target = _target(form_name)
	payload = _post_staff(
		target,
		SECTION_RECORDS_PATH,
		{
			"subject_register_id": target.register_id,
			"subject_record_id": subject_record_id.strip(),
			"section_register_id": section_register_id.strip(),
		},
		"get_section_records",
	)
	return payload if isinstance(payload, list) else []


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


def _post_staff(target: _Target, path: str, request_payload: dict, action: str, *, search_text: str = ""):
	"""One staff-envelope POST with the caller's session; returns ``response_payload``."""
	auth = frappe.get_request_header("Authorization")
	csrf = frappe.get_request_header("X-CSRF-Token")
	if not auth or not csrf:
		raise StaffAPIError("Missing Authorization or X-CSRF-Token header", kind="unauthorized")

	url = f"{target.base_url}{path}"
	label = target.label
	envelope = staff_envelope(
		request_payload,
		sender_app=_SENDER_APP,
		timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
		page_size=100,
		search_text=search_text,
		include_instance_id=False,
		include_sort_by=False,
		empty_filter={},
	)
	try:
		response = requests.post(
			url,
			headers={
				"Authorization": auth,
				"X-CSRF-Token": csrf,
				"Content-Type": "application/json",
				"Accept": "application/json",
			},
			cookies={"X-CSRF-Token": csrf},
			json=envelope,
			timeout=_TIMEOUT_SECONDS,
		)
	except requests.RequestException as exc:
		frappe.log_error(title=f"{label} unreachable", message=f"{action} {url}: {exc}")
		raise StaffAPIError(f"{label} is unreachable", kind="unavailable") from exc

	failure = http_failure(response)
	if failure:
		kind, code, snippet = failure
		if code in (401, 403):
			raise StaffAPIError(f"{label} refused the token (HTTP {code}): {snippet}", kind="unauthorized")
		raise StaffAPIError(
			f"{label} {action} failed (HTTP {code}): {snippet}",
			kind="unavailable" if kind == "server" else "rejected",
		)

	try:
		body = response.json()
	except ValueError as exc:
		raise StaffAPIError(f"{label} returned non-JSON for {action}", kind="unavailable") from exc
	header = body.get("response_header") if isinstance(body, dict) else None
	if not isinstance(header, dict) or header.get("response_status") != "SUCCESS":
		message = (header or {}).get("response_error_message") or (header or {}).get("response_error_code")
		raise StaffAPIError(f"{label} rejected {action}: {message or 'unknown error'}")
	return (body.get("response_body") or {}).get("response_payload")
