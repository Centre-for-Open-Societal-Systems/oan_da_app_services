"""Registry intake form by form_name: Settings ids, forwarded SSO, one staff call per request.

HTTP and Settings reads are stubbed. Nothing here writes Settings or calls a live registry.
"""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

import frappe

from da_services.api.v1.registry_intake_form import get_registry_intake_form
from da_services.integrations.registry_intake_form import (
	finalize_intake_submission,
	render_intake_form,
	save_intake_section,
)
from da_services.services.utils import StaffAPIError

_CLIENT = "da_services.integrations.registry_intake_form.client"
_API = "da_services.api.v1.registry_intake_form"
# The POST itself is the shared helper's.
_POST = "da_services.services.utils.requests.post"
_SETTINGS = frappe._dict(
	livestock_registry_domain="staff-livestock.test",
	livestock_registry_register_id="reg-livestock",
	livestock_registry_form_register_id="form-livestock",
)
_FORM = {"form_id": "form-livestock", "tabs": [{"tab_id": "tab-1", "sections": []}]}


def _response(status_code: int, body: dict) -> Mock:
	return Mock(status_code=status_code, json=Mock(return_value=body), text="", url="")


def _success(payload) -> Mock:
	return _response(
		200,
		{"response_header": {"response_status": "SUCCESS"}, "response_body": {"response_payload": payload}},
	)


def _headers(name: str):
	return {"Authorization": "Bearer caller-token", "X-CSRF-Token": "caller-csrf"}.get(name)


class TestRenderIntakeForm(unittest.TestCase):
	def _render(self, form_name="livestock", *, settings=_SETTINGS, headers=_headers, response=None):
		post = Mock(return_value=response or _success(_FORM))
		with (
			patch(f"{_CLIENT}.frappe.db.get_value", return_value=settings),
			patch(f"{_CLIENT}.frappe.get_request_header", side_effect=headers),
			patch(_POST, post),
		):
			return render_intake_form(form_name), post

	def test_livestock_renders_the_settings_form_with_the_caller_session(self):
		result, post = self._render(" Livestock ")

		self.assertEqual(
			result,
			{
				"form_name": "livestock",
				"register_id": "reg-livestock",
				"form_id": "form-livestock",
				"intake_form": _FORM,
			},
		)
		post.assert_called_once()
		args, kwargs = post.call_args
		self.assertEqual(args[0], "https://staff-livestock.test/intake-form-metadata/render_intake_form")
		self.assertEqual(kwargs["json"]["request_body"]["request_payload"], {"form_id": "form-livestock"})
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer caller-token")
		self.assertEqual(kwargs["headers"]["X-CSRF-Token"], "caller-csrf")
		self.assertEqual(kwargs["cookies"], {"X-CSRF-Token": "caller-csrf"})
		self.assertEqual(kwargs["json"]["request_header"]["sender_app_mnemonic"], "da-services")

	def test_code_list_sources_are_pointed_at_get_master_data(self):
		code_list = {
			"type": "api",
			"method": "POST",
			"service": "attributes",
			"endpoint": "values",
			"params": {"page_size": 500, "attribute_id": "LIVESTOCK_SEX"},
			"labelKey": "value_display",
			"valueKey": "value_code",
		}
		geo = {
			"type": "api",
			"method": "POST",
			"service": "master-data",
			"valuesEndpoint": "geo-level-values",
		}
		static = {"type": "static", "options": [{"label": "Yes", "value": True}]}
		form = {
			"form_id": "form-livestock",
			"tabs": [
				{
					"sections": [
						{"widgets": [{"widget-data-source": geo}, {"widget-data-source": static}]},
						{"widget-data-columns": [{"column-key": "gender", "widget-data-source": code_list}]},
					]
				}
			],
		}
		result, _post = self._render(response=_success(form))

		sections = result["intake_form"]["tabs"][0]["sections"]
		self.assertEqual(
			sections[1]["widget-data-columns"][0]["widget-data-source"],
			{
				"type": "api",
				"method": "POST",
				"service": "get_master_data",
				"endpoint": "values",
				"params": {"page_size": 500, "data_type": "attribute", "attribute_id": "LIVESTOCK_SEX"},
				"labelKey": "value_display",
				"valueKey": "value_id",
			},
		)
		# Other sources are left as the registry sent them.
		self.assertEqual(sections[0]["widgets"][0]["widget-data-source"]["service"], "master-data")
		self.assertEqual(sections[0]["widgets"][1]["widget-data-source"], static)

	def test_unknown_or_missing_form_name_is_rejected_before_any_call(self):
		for form_name in (None, "", "crop"):
			with self.subTest(form_name=form_name), patch(_POST) as post:
				with self.assertRaises(frappe.ValidationError):
					render_intake_form(form_name)
				post.assert_not_called()

	def test_blank_settings_value_is_a_config_error(self):
		settings = frappe._dict(_SETTINGS, livestock_registry_form_register_id="")
		with self.assertRaises(StaffAPIError) as caught:
			self._render(settings=settings)
		self.assertEqual(caught.exception.kind, "config")
		self.assertIn("Livestock Registry Form Register ID", str(caught.exception))

	def test_missing_caller_csrf_is_unauthorized_without_a_call(self):
		with self.assertRaises(StaffAPIError) as caught:
			self._render(headers=lambda name: "Bearer caller-token" if name == "Authorization" else None)
		self.assertEqual(caught.exception.kind, "unauthorized")

	def test_staff_csrf_refusal_is_unauthorized(self):
		refused = _response(
			403,
			{"response_header": {"response_error_message": "Forbidden. CSRF token missing or invalid."}},
		)
		with self.assertRaises(StaffAPIError) as caught:
			self._render(response=refused)
		self.assertEqual(caught.exception.kind, "unauthorized")

	def test_registry_refusal_is_rejected(self):
		refused = _response(
			200,
			{
				"response_header": {
					"response_status": "ERROR",
					"response_error_message": "Breed does not match",
				}
			},
		)
		with self.assertRaises(StaffAPIError) as caught:
			self._render(response=refused)
		self.assertEqual(caught.exception.kind, "rejected")


class TestSaveAndFinalize(unittest.TestCase):
	def _call(self, func, response, **kwargs):
		post = Mock(return_value=response)
		with (
			patch(f"{_CLIENT}.frappe.db.get_value", return_value=_SETTINGS),
			patch(f"{_CLIENT}.frappe.get_request_header", side_effect=_headers),
			patch(_POST, post),
		):
			return func("livestock", **kwargs), post

	def test_save_sends_the_section_with_the_settings_form_and_the_draft(self):
		saved = {
			"submission_id": "sub-1",
			"section_payloads": [{"records": [{"internal_record_id": "row-1"}]}],
		}
		rows = [{"ear_tag_id": "ET2149721223", "link_internal_record_id": "row-1"}]

		result, post = self._call(
			save_intake_section,
			_success(saved),
			submission_id="sub-1",
			section_id="livestock_animal_details_section_01",
			section_register_id="reg-animal",
			section_payload=rows,
		)

		self.assertEqual(result, saved)
		args, kwargs = post.call_args
		self.assertEqual(args[0], "https://staff-livestock.test/intake-form-data/save_intake_form_submission")
		self.assertEqual(
			kwargs["json"]["request_body"]["request_payload"],
			{
				"submission_id": "sub-1",
				"form_id": "form-livestock",
				"register_id": "reg-livestock",
				"section_id": "livestock_animal_details_section_01",
				"section_register_id": "reg-animal",
				"section_payload": rows,
			},
		)
		self.assertEqual(kwargs["cookies"], {"X-CSRF-Token": "caller-csrf"})

	def test_save_refuses_a_bad_section_before_any_call(self):
		cases = {
			"no rows": {"section_id": "s", "section_register_id": "r", "section_payload": []},
			"rows not objects": {"section_id": "s", "section_register_id": "r", "section_payload": ["x"]},
			"no section": {"section_id": "", "section_register_id": "r", "section_payload": [{"a": 1}]},
			"blank draft id": {
				"section_id": "s",
				"section_register_id": "r",
				"section_payload": [{"a": 1}],
				"submission_id": " ",
			},
		}
		for name, kwargs in cases.items():
			with self.subTest(name), patch(_POST) as post:
				with self.assertRaises(frappe.ValidationError):
					save_intake_section("livestock", **kwargs)
				post.assert_not_called()

	def test_save_without_a_submission_id_back_is_rejected(self):
		with self.assertRaises(StaffAPIError) as caught:
			self._call(
				save_intake_section,
				_success({}),
				section_id="s",
				section_register_id="r",
				section_payload=[{"a": 1}],
			)
		self.assertEqual(caught.exception.kind, "rejected")

	def test_finalize_sends_the_draft_and_requires_it(self):
		result, post = self._call(
			finalize_intake_submission, _success({"submission_id": "sub-1"}), submission_id="sub-1"
		)
		self.assertEqual(result, {"submission_id": "sub-1"})
		args, kwargs = post.call_args
		self.assertEqual(
			args[0], "https://staff-livestock.test/intake-form-data/finalize_intake_form_submission"
		)
		self.assertEqual(kwargs["json"]["request_body"]["request_payload"], {"submission_id": "sub-1"})
		with self.assertRaises(frappe.ValidationError):
			finalize_intake_submission("livestock", submission_id="")


class TestRegistryIntakeFormRoute(unittest.TestCase):
	def _get(self, render):
		previous = frappe.local.response
		frappe.local.response = frappe._dict()
		try:
			with (
				patch(f"{_API}.render_intake_form", render),
				patch(f"{_API}.frappe.log_error") as log_error,
			):
				result = get_registry_intake_form(form_name="livestock")
				return result, frappe.local.response.get("http_status_code"), log_error
		finally:
			frappe.local.response = previous

	def test_success_returns_the_rendered_form(self):
		data = {"form_name": "livestock", "register_id": "r", "form_id": "f", "intake_form": _FORM}
		render = Mock(return_value=data)
		result, _status, _log = self._get(render)
		self.assertEqual(result["data"], data)
		render.assert_called_once_with("livestock")

	def test_registry_errors_map_to_a_stable_status_code_and_message(self):
		cases = {
			"config": (500, "REGISTRY_NOT_CONFIGURED"),
			# No access to the registry is not a signed-out session.
			"unauthorized": (403, "REGISTRY_ACCESS_DENIED"),
			"unavailable": (503, "SERVICE_UNAVAILABLE"),
			"rejected": (502, "BAD_GATEWAY"),
			"something new": (502, "BAD_GATEWAY"),
		}
		for kind, (status, code) in cases.items():
			with self.subTest(kind=kind):
				error = StaffAPIError("https://internal.host set Livestock Registry Domain", kind=kind)
				result, got, log_error = self._get(Mock(side_effect=error))
				self.assertEqual((got, result["code"], result["status"]), (status, code, "error"))
				# The detail is logged once, never returned.
				self.assertNotIn("internal.host", result["message"])
				self.assertEqual(result["details"], {})
				log_error.assert_called_once()
				self.assertIn("internal.host", log_error.call_args.kwargs["message"])
