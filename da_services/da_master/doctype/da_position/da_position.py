# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

from frappe.model.document import Document

# The positions Development Agents hold: the DA Registry's code and the Master Data code. They get
# Is Development Agent ticked when they are created (and by the patch for existing sites), so My
# Teams lists their holders without a manual Desk step.
DEVELOPMENT_AGENT_CODES = ("AGENT", "DEVELOPMENT_AGENT")


class DAPosition(Document):
	def before_insert(self):
		# Runs before naming: the name is the code, so normalise it first.
		self.position_code = (self.position_code or "").strip().upper()
		if self.position_code in DEVELOPMENT_AGENT_CODES:
			self.is_development_agent = 1

	def validate(self):
		self.position_name = (self.position_name or "").strip()
