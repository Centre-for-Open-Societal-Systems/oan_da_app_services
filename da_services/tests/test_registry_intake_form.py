"""Registry intake form by form_name: Settings ids, forwarded SSO, one staff call per request.

HTTP and Settings reads are stubbed. Nothing here writes Settings or calls a live registry.
"""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

import frappe

from da_services.api.v1.registry_intake_form import (
	finalize_registry_intake,
	get_all_intake_forms,
	get_registry_intake_form,
	get_registry_intake_section_records,
	save_registry_intake_section,
	search_registry_intake_records,
)
from da_services.integrations.registry_intake_form import (
	finalize_intake_submission,
	list_intake_forms,
	render_intake_form,
	save_intake_section,
	search_register,
	section_records,
)
from da_services.services.utils import StaffAPIError

_CLIENT = "da_services.integrations.registry_intake_form.client"
_API = "da_services.api.v1.registry_intake_form"
# The POST itself is the shared helper's.
_POST = "da_services.services.utils.requests.post"
_SETTINGS = frappe._dict(
	livestock_registry_domain="staff-livestock.test",
	livestock_registry_register_id="reg-livestock",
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
	def _render(
		self,
		form_name="livestock",
		form_id="form-livestock",
		*,
		settings=_SETTINGS,
		headers=_headers,
		response=None,
	):
		post = Mock(return_value=response or _success(_FORM))
		with (
			patch(f"{_CLIENT}.frappe.db.get_value", return_value=settings),
			patch(f"{_CLIENT}.frappe.get_request_header", side_effect=headers),
			patch(_POST, post),
		):
			return render_intake_form(form_name, form_id), post

	def test_livestock_renders_the_settings_form_with_the_caller_session(self):
		result, post = self._render(" Livestock ", " form-livestock ")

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

	def test_place_lists_are_pointed_at_get_master_data_by_level(self):
		def place(level_id):
			return {
				"endpoint": "geo-level-values",
				"labelKey": "level_value_mnemonic",
				"method": "POST",
				"params": {"level_id": level_id},
				"service": "master-data",
				"type": "api",
				"valueKey": "level_value_id",
			}

		picker = {
			"type": "api",
			"method": "POST",
			"service": "master-data",
			"valuesEndpoint": "geo-level-values",
		}
		keys = ("cluster_region", "cluster_zone", "cluster_woreda", "cluster_kebele")
		columns = [
			{"column-key": key, "widget-data-source": place(f"l{n}")}
			| ({"oan-parent-column": keys[n - 2]} if n > 1 else {})
			for n, key in enumerate(keys, 1)
		]
		# A zone list whose column names no parent column.
		columns.append({"column-key": "home_zone", "widget-data-source": place("l2")})
		form = {"tabs": [{"sections": [{"widget-data-columns": columns}, {"widget-data-source": picker}]}]}
		result, _post = self._render(response=_success(form))

		sections = result["intake_form"]["tabs"][0]["sections"]
		got = [c["widget-data-source"] for c in sections[0]["widget-data-columns"]]
		self.assertEqual(
			got[2],
			{
				"endpoint": "geo-level-values",
				"labelKey": "name",
				"method": "POST",
				"params": {"data_type": "geo", "field_name": "woreda", "parent": "cluster_zone"},
				"service": "get_master_data",
				"type": "api",
				"valueKey": "id",
			},
		)
		self.assertEqual(
			[(s["params"]["field_name"], s["params"].get("parent")) for s in got],
			[
				("region", "ET"),
				("zone", "cluster_region"),
				("woreda", "cluster_zone"),
				("kebele", "cluster_woreda"),
				("zone", None),
			],
		)
		# The place picker has no level_id: left as the registry sent it.
		self.assertEqual(sections[1]["widget-data-source"], picker)

	def test_cropsown_renders_its_own_settings_form(self):
		settings = frappe._dict(
			crop_registry_domain="staff-crop.test",
			crop_registry_register_id="reg-crop",
		)
		result, post = self._render("CropSown", "form-crop", settings=settings)

		self.assertEqual(
			(result["form_name"], result["register_id"], result["form_id"]),
			("cropsown", "reg-crop", "form-crop"),
		)
		args, kwargs = post.call_args
		self.assertEqual(args[0], "https://staff-crop.test/intake-form-metadata/render_intake_form")
		self.assertEqual(kwargs["json"]["request_body"]["request_payload"], {"form_id": "form-crop"})

	def test_cropsown_without_its_register_id_is_a_config_error(self):
		settings = frappe._dict(crop_registry_domain="staff-crop.test")
		with self.assertRaises(StaffAPIError) as caught:
			self._render("cropsown", "form-crop", settings=settings)
		self.assertEqual(caught.exception.kind, "config")
		self.assertIn("Crop Sown Registry Register ID", str(caught.exception))

	def test_unknown_or_missing_form_name_is_rejected_before_any_call(self):
		for form_name in (None, "", "crop"):
			with self.subTest(form_name=form_name), patch(_POST) as post:
				with self.assertRaises(frappe.ValidationError):
					render_intake_form(form_name, "form-livestock")
				post.assert_not_called()

	def test_a_missing_form_id_is_rejected_before_any_call(self):
		for form_id in (None, "", "  ", 7):
			with self.subTest(form_id=form_id), patch(_POST) as post:
				with self.assertRaises(frappe.ValidationError):
					render_intake_form("livestock", form_id)
				post.assert_not_called()

	def test_blank_settings_value_is_a_config_error(self):
		settings = frappe._dict(_SETTINGS, livestock_registry_register_id="")
		with self.assertRaises(StaffAPIError) as caught:
			self._render(settings=settings)
		self.assertEqual(caught.exception.kind, "config")
		self.assertIn("Livestock Registry Register ID", str(caught.exception))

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

	def test_registry_refusal_keeps_the_registry_reason_as_plain_text(self):
		long = "x" * 400
		cases = {
			"<b>Breed</b> does not\n match": "Breed does not match",
			long: "x" * 299 + "…",
			"": None,
		}
		for message, expected in cases.items():
			refused = _response(
				400,
				{"response_header": {"response_status": "ERROR", "response_error_message": message}},
			)
			with self.subTest(message=message[:20]), self.assertRaises(StaffAPIError) as caught:
				self._render(response=refused)
			self.assertEqual(caught.exception.registry_message, expected)

	def test_a_refused_token_has_no_registry_reason(self):
		refused = _response(403, {"response_header": {"response_error_message": "Forbidden."}})
		with self.assertRaises(StaffAPIError) as caught:
			self._render(response=refused)
		self.assertIsNone(caught.exception.registry_message)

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
			form_id="form-livestock",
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
			"no form id": {
				"form_id": "",
				"section_id": "s",
				"section_register_id": "r",
				"section_payload": [{"a": 1}],
			},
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
					save_intake_section("livestock", **{"form_id": "f", **kwargs})
				post.assert_not_called()

	def test_save_without_a_submission_id_back_is_rejected(self):
		with self.assertRaises(StaffAPIError) as caught:
			self._call(
				save_intake_section,
				_success({}),
				form_id="f",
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
				result = get_registry_intake_form(form_name="livestock", form_id="form-livestock")
				return result, frappe.local.response.get("http_status_code"), log_error
		finally:
			frappe.local.response = previous

	def test_success_returns_the_rendered_form(self):
		data = {"form_name": "livestock", "register_id": "r", "form_id": "f", "intake_form": _FORM}
		render = Mock(return_value=data)
		result, _status, _log = self._get(render)
		self.assertEqual(result["data"], data)
		render.assert_called_once_with("livestock", "form-livestock")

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

	def test_each_error_says_what_failed_in_the_users_words(self):
		cases = {
			"config": "The Livestock Registry is not set up in DA Services yet, so we could not open this "
			"survey form. Please contact your administrator.",
			"unauthorized": "Your account does not have access to the Livestock Registry, so we could not "
			"open this survey form. Please contact your administrator.",
			"unavailable": "The Livestock Registry could not be reached, so we could not open this survey "
			"form. Please try again in a few minutes.",
			"rejected": "The Livestock Registry could not open this survey form and did not say why. "
			"Please try again; if it keeps failing, contact support.",
		}
		for kind, message in cases.items():
			with self.subTest(kind=kind):
				result, _status, _log = self._get(Mock(side_effect=StaffAPIError("x", kind=kind)))
				self.assertEqual(result["message"], message)

	def test_a_refusal_with_a_reason_names_it(self):
		error = StaffAPIError("Refused", registry_message="Breed does not match the species.")
		result, status, _log = self._get(Mock(side_effect=error))
		self.assertEqual(status, 502)
		self.assertEqual(
			result["message"],
			"The Livestock Registry could not open this survey form: Breed does not match the species.",
		)
		self.assertEqual(result["details"], {"registry_message": "Breed does not match the species."})

	def test_a_reason_is_only_shown_for_a_refusal(self):
		error = StaffAPIError("down", kind="unavailable", registry_message="not for the user")
		result, _status, _log = self._get(Mock(side_effect=error))
		self.assertNotIn("not for the user", result["message"])
		self.assertEqual(result["details"], {})


class TestSaveAndFinalizeRoute(unittest.TestCase):
	def _call(self, route, target, error, **body):
		previous = frappe.local.response
		frappe.local.response = frappe._dict()
		try:
			with patch(f"{_API}.{target}", Mock(side_effect=error)), patch(f"{_API}.frappe.log_error"):
				return route(**body), frappe.local.response.get("http_status_code")
		finally:
			frappe.local.response = previous

	def _save(self, error, form_name="livestock"):
		body = {
			"form_name": form_name,
			"form_id": "f",
			"section_id": "s",
			"section_register_id": "r",
			"section_payload": [{"a": 1}],
		}
		return self._call(save_registry_intake_section, "save_intake_section", error, **body)

	def _finalize(self, error, form_name="livestock"):
		return self._call(
			finalize_registry_intake,
			"finalize_intake_submission",
			error,
			form_name=form_name,
			submission_id="sub-1",
		)

	def test_a_refused_step_says_why_and_what_to_do(self):
		result, status = self._save(StaffAPIError("x", registry_message="Ear tag ET1 is already registered."))
		self.assertEqual(status, 502)
		self.assertEqual(
			result["message"],
			"The Livestock Registry did not accept this step: Ear tag ET1 is already registered. "
			"Please correct it and submit again.",
		)
		self.assertEqual(result["details"], {"registry_message": "Ear tag ET1 is already registered."})

	def test_a_refused_finalize_says_why(self):
		result, _status = self._finalize(
			StaffAPIError("x", registry_message="Submission already finalized"), form_name="cropsown"
		)
		self.assertEqual(
			result["message"],
			"The Crop Sown Registry did not accept the survey for approval: Submission already "
			"finalized. Please correct it and submit again.",
		)

	def test_save_and_finalize_without_a_reason(self):
		result, status = self._save(StaffAPIError("x", kind="unavailable"))
		self.assertEqual(status, 503)
		self.assertEqual(
			result["message"],
			"The Livestock Registry could not be reached, so we could not save this step of the "
			"survey. Please try again in a few minutes.",
		)
		result, status = self._finalize(StaffAPIError("no submission_id"))
		self.assertEqual(status, 502)
		self.assertEqual(
			result["message"],
			"The Livestock Registry could not send the survey for approval and did not say why. "
			"Please try again; if it keeps failing, contact support.",
		)
		self.assertEqual(result["details"], {})


class TestListIntakeForms(unittest.TestCase):
	def _list(self, form_name, settings):
		forms = [{"form_id": "form-1", "form_mnemonic": "Livestock Intake"}]
		post = Mock(return_value=_success(forms))
		with (
			patch(f"{_CLIENT}.frappe.db.get_value", return_value=settings),
			patch(f"{_CLIENT}.frappe.get_request_header", side_effect=_headers),
			patch(_POST, post),
		):
			return list_intake_forms(form_name), post, forms

	def test_each_registry_is_asked_for_its_forms_by_its_settings_register(self):
		cases = {
			"livestock": (_SETTINGS, "https://staff-livestock.test", "reg-livestock"),
			"cropsown": (
				frappe._dict(crop_registry_domain="staff-crop.test", crop_registry_register_id="reg-crop"),
				"https://staff-crop.test",
				"reg-crop",
			),
		}
		for form_name, (settings, host, register_id) in cases.items():
			with self.subTest(form_name=form_name):
				result, post, forms = self._list(form_name, settings)
				self.assertEqual(result, forms)
				args, kwargs = post.call_args
				self.assertEqual(args[0], f"{host}/intake-form-metadata/get_all_intake_forms")
				body = kwargs["json"]["request_body"]
				self.assertEqual(body["request_payload"], {"register_id": register_id})
				self.assertEqual(body["pagination_request"]["page_size"], 100)
				self.assertEqual(body["pagination_request"]["filter_by"], {})
				self.assertEqual(kwargs["headers"]["Authorization"], "Bearer caller-token")

	def test_an_unknown_form_name_is_rejected_before_any_call(self):
		with patch(_POST) as post, self.assertRaises(frappe.ValidationError):
			list_intake_forms("poultry")
		post.assert_not_called()

	def test_the_route_returns_the_forms_and_maps_registry_errors(self):
		previous = frappe.local.response
		frappe.local.response = frappe._dict()
		try:
			with patch(f"{_API}.list_intake_forms", return_value=[{"form_id": "f"}]) as listing:
				result = get_all_intake_forms(form_name="cropsown")
			self.assertEqual(result["data"], [{"form_id": "f"}])
			listing.assert_called_once_with("cropsown")
			with (
				patch(f"{_API}.list_intake_forms", side_effect=StaffAPIError("x", kind="unavailable")),
				patch(f"{_API}.frappe.log_error"),
			):
				result = get_all_intake_forms(form_name="livestock")
			self.assertEqual(
				(frappe.local.response.get("http_status_code"), result["code"]), (503, "SERVICE_UNAVAILABLE")
			)
		finally:
			frappe.local.response = previous


_CROP_SETTINGS = frappe._dict(crop_registry_domain="staff-crop.test", crop_registry_register_id="reg-crop")


class TestSearchAndSectionRecords(unittest.TestCase):
	"""Reading a farmer's earlier records back: the crop record of a season, and its plans."""

	def _call(self, fn, *args, payload=None, **kwargs):
		post = Mock(return_value=_success(payload))
		with (
			patch(f"{_CLIENT}.frappe.db.get_value", return_value=_CROP_SETTINGS),
			patch(f"{_CLIENT}.frappe.get_request_header", side_effect=_headers),
			patch(_POST, post),
		):
			return fn(*args, **kwargs), post

	def test_search_asks_the_settings_register_by_the_text_with_the_caller_session(self):
		rows = [{"internal_record_id": "rec-1", "record_name": "FR-6095127685"}]
		result, post = self._call(search_register, "cropsown", " FR-6095127685 ", payload=rows)

		self.assertEqual(result, rows)
		args, kwargs = post.call_args
		self.assertEqual(args[0], "https://staff-crop.test/register-data/search_in_a_register")
		body = kwargs["json"]["request_body"]
		self.assertEqual(body["request_payload"], {"register_id": "reg-crop"})
		self.assertEqual(body["pagination_request"]["search_text"], "FR-6095127685")
		self.assertEqual(body["pagination_request"]["page_size"], 50)
		self.assertEqual(kwargs["headers"]["Authorization"], "Bearer caller-token")

	def test_section_records_asks_one_records_rows_on_a_register(self):
		plans = [{"internal_record_id": "plan-1", "land_id": "6f1c7e69"}]
		result, post = self._call(
			section_records, "cropsown", record_id=" rec-1 ", section_register_id=" reg-plan ", payload=plans
		)

		self.assertEqual(result, plans)
		args, kwargs = post.call_args
		self.assertEqual(args[0], "https://staff-crop.test/register-data/get_section_records")
		self.assertEqual(
			kwargs["json"]["request_body"]["request_payload"],
			{
				"subject_register_id": "reg-crop",
				"subject_record_id": "rec-1",
				"section_register_id": "reg-plan",
			},
		)

	def test_an_answer_that_is_not_a_list_reads_as_no_rows(self):
		self.assertEqual(self._call(search_register, "cropsown", "FR-1", payload=None)[0], [])
		self.assertEqual(
			self._call(section_records, "cropsown", record_id="r", section_register_id="s", payload={})[0], []
		)

	def test_missing_text_or_ids_are_rejected_before_any_call(self):
		cases = [
			lambda: search_register("cropsown", "  "),
			lambda: search_register("cropsown", None),
			lambda: section_records("cropsown", record_id="", section_register_id="s"),
			lambda: section_records("cropsown", record_id="r", section_register_id=None),
			lambda: search_register("poultry", "FR-1"),
		]
		for case in cases:
			with self.subTest(case=case), patch(_POST) as post, self.assertRaises(frappe.ValidationError):
				with patch(f"{_CLIENT}.frappe.db.get_value", return_value=_CROP_SETTINGS):
					case()
			post.assert_not_called()

	def test_the_routes_return_the_rows_and_map_registry_errors(self):
		previous = frappe.local.response
		frappe.local.response = frappe._dict()
		try:
			with patch(f"{_API}.search_register", return_value=[{"internal_record_id": "r"}]) as search:
				result = search_registry_intake_records(form_name="cropsown", search_text="FR-1")
			self.assertEqual(result["data"], [{"internal_record_id": "r"}])
			search.assert_called_once_with("cropsown", "FR-1")

			with patch(f"{_API}.section_records", return_value=[{"land_id": "L"}]) as rows:
				result = get_registry_intake_section_records(
					form_name="cropsown", record_id="r", section_register_id="s"
				)
			self.assertEqual(result["data"], [{"land_id": "L"}])
			rows.assert_called_once_with("cropsown", record_id="r", section_register_id="s")

			with (
				patch(f"{_API}.section_records", side_effect=StaffAPIError("x", kind="unauthorized")),
				patch(f"{_API}.frappe.log_error"),
			):
				result = get_registry_intake_section_records(
					form_name="cropsown", record_id="r", section_register_id="s"
				)
			self.assertEqual(
				(frappe.local.response.get("http_status_code"), result["code"]),
				(403, "REGISTRY_ACCESS_DENIED"),
			)
		finally:
			frappe.local.response = previous
