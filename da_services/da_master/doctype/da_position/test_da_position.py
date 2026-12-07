# Copyright (c) 2026, COSS - Centre for Open Societal Systems and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.da_master.doctype.da_position import da_position
from da_services.patches.v1_0 import tick_development_agent_positions

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

DA_CODE = "TEST_POS_DA"
OTHER_CODE = "TEST_POS_OTHER"


class IntegrationTestDAPosition(IntegrationTestCase):
	def setUp(self):
		frappe.db.delete("DA Position", {"name": ("in", [DA_CODE, OTHER_CODE])})
		self.codes = patch.object(da_position, "DEVELOPMENT_AGENT_CODES", (DA_CODE,))
		self.codes.start()

	def tearDown(self):
		self.codes.stop()
		frappe.db.delete("DA Position", {"name": ("in", [DA_CODE, OTHER_CODE])})

	def _insert(self, code):
		return frappe.get_doc(
			{"doctype": "DA Position", "position_code": code, "position_name": code}
		).insert(ignore_permissions=True)

	def test_development_agent_position_is_ticked_on_insert(self):
		"""The code is normalised first, so a lower-case Development Agent code is ticked too."""
		self.assertEqual(self._insert(DA_CODE.lower()).is_development_agent, 1)
		self.assertEqual(self._insert(OTHER_CODE).is_development_agent, 0)

	def test_patch_ticks_existing_development_agent_positions(self):
		self._insert(DA_CODE)
		self._insert(OTHER_CODE)
		frappe.db.set_value("DA Position", DA_CODE, "is_development_agent", 0)
		tick_development_agent_positions.execute()
		flags = dict(
			frappe.get_all(
				"DA Position",
				filters={"name": ("in", [DA_CODE, OTHER_CODE])},
				fields=["name", "is_development_agent"],
				as_list=True,
			)
		)
		self.assertEqual(flags, {DA_CODE: 1, OTHER_CODE: 0})
