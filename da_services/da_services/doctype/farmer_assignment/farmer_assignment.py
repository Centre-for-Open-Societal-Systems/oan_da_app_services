# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Farmer Assignment: a farmer assigned to a Development Agent posted to the farmer's Kebele.

Filled by the Assign Farmer form (POST /farmer-assignments) or the Desk. Region, Zone,
Woreda and Kebele must be one chain of the geo masters; the agent must have an Effective
DA Kebele Assignment on that Kebele; a farmer is assigned to an agent once. After insert the
agent gets a DA Notification (kind Assignment).
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

# (child field, its doctype, the parent field on that doctype)
_GEO_CHAIN = (
	("zone", "DA Zone", "region"),
	("woreda", "DA Woreda", "zone"),
	("kebele", "DA Kebele", "woreda"),
)


class FarmerAssignment(Document):
	def before_insert(self):
		self.assigned_by = frappe.session.user
		self.assigned_at = now_datetime()

	def after_insert(self):
		self.notify_agent()

	def notify_agent(self):
		"""Tell the agent in the app (DA Notification). Best effort: a failure is logged and
		does not undo the assignment."""
		from da_services.services import notifications

		farmer = self.farmer_name or self.farmer_id
		try:
			notifications.notify(
				self.agent,
				kind="Assignment",
				title=_("New farmer assigned: {0}").format(farmer),
				body=_("{0} ({1}) in Kebele {2} has been assigned to you.").format(
					farmer, self.farmer_id, self.kebele
				),
				href=f"/farmers/{self.farmer_id}",
				event="farmer.assigned",
				reference_doctype=self.doctype,
				reference_name=self.name,
				da_id=self.da_id,
				source="Farmer Assignment",
			)
		except Exception:
			frappe.log_error(title=f"Farmer Assignment {self.name}: notification failed")

	def validate(self):
		self.farmer_id = (self.farmer_id or "").strip()
		self.validate_geo_chain()
		self.validate_agent_posted_to_kebele()
		self.validate_not_duplicate()

	def validate_geo_chain(self):
		for field, doctype, parent_field in _GEO_CHAIN:
			parent = frappe.db.get_value(doctype, self.get(field), parent_field)
			if parent != self.get(parent_field):
				frappe.throw(
					_("{0} {1} is not in {2} {3}.").format(
						doctype, self.get(field), parent_field.capitalize(), self.get(parent_field)
					),
					frappe.ValidationError,
				)

	def validate_agent_posted_to_kebele(self):
		if not frappe.db.exists(
			"DA Kebele Assignment", {"user": self.agent, "kebele": self.kebele, "state": "Effective"}
		):
			frappe.throw(
				_("Agent {0} is not posted to Kebele {1}.").format(self.agent, self.kebele),
				frappe.ValidationError,
			)

	def validate_not_duplicate(self):
		existing = frappe.db.exists(
			"Farmer Assignment",
			{"agent": self.agent, "farmer_id": self.farmer_id, "name": ("!=", self.name or "")},
		)
		if existing:
			frappe.throw(
				_("Farmer {0} is already assigned to agent {1} ({2}).").format(
					self.farmer_id, self.agent, existing
				),
				frappe.DuplicateEntryError,
			)
