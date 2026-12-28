"""Amharic messages: translations/am.csv and the language a request asks for."""

import csv
import re
from pathlib import Path

import frappe
from frappe import _
from frappe.tests import IntegrationTestCase

from da_services.api.v1.grievance import _UPSTREAM_MSG
from da_services.setup.install import enable_portal_languages

AM_CSV = Path(frappe.get_app_path("da_services", "translations", "am.csv"))
PLACEHOLDER = re.compile(r"\{[^{}]*\}")


class TestAmharicTranslations(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()
		frappe.local.lang = "en"

	def test_every_translation_keeps_the_placeholders_of_its_source(self):
		with AM_CSV.open(encoding="utf-8", newline="") as f:
			rows = list(csv.reader(f))
		self.assertTrue(rows)
		for row in rows:
			self.assertEqual(len(row), 2, row)
			source, translation = row
			self.assertTrue(translation.strip(), source)
			self.assertEqual(
				sorted(PLACEHOLDER.findall(source)), sorted(PLACEHOLDER.findall(translation)), source
			)

	def test_a_message_is_amharic_for_am_and_english_otherwise(self):
		with AM_CSV.open(encoding="utf-8", newline="") as f:
			source, translation = next(csv.reader(f))
		frappe.local.lang = "am"
		self.assertEqual(_(source), translation)
		frappe.local.lang = "en"
		self.assertEqual(_(source), source)

	def test_a_message_kept_in_a_module_constant_follows_the_request_language(self):
		english = "Grievance Service could not complete the request. Try again shortly."
		self.assertEqual(str(_UPSTREAM_MSG), english)
		frappe.local.lang = "am"
		self.assertNotEqual(str(_UPSTREAM_MSG), english)

	def test_amharic_is_enabled_so_accept_language_selects_it(self):
		frappe.db.set_value("Language", "am", "enabled", 0)
		frappe.client_cache.delete_value("languages")
		enable_portal_languages()
		self.assertIn("am", frappe.translate.get_all_languages())
