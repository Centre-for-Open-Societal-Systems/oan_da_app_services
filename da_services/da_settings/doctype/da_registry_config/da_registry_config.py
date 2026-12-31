# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class DARegistryConfig(Document):
	def validate(self):
		seen: set[str] = set()
		for row in self.get("sections") or []:
			key = (row.section_key or "").strip().lower()
			if not key:
				continue
			if key in seen:
				frappe.throw(_("Duplicate section key: {0}").format(key))
			seen.add(key)
			row.section_key = key
