"""Tick Is Development Agent on the existing DA Positions Development Agents hold (AGENT,
DEVELOPMENT_AGENT), so My Teams lists their holders without a manual Desk step. New ones are
ticked on insert (DAPosition.before_insert)."""

import frappe

from da_services.da_master.doctype.da_position import da_position


def execute():
	for name in frappe.get_all(
		"DA Position", filters={"name": ("in", da_position.DEVELOPMENT_AGENT_CODES)}, pluck="name"
	):
		frappe.db.set_value("DA Position", name, "is_development_agent", 1)
