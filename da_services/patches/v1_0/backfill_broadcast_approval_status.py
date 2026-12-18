"""Mark existing DA Broadcast rows as Approved.

Historical broadcasts already delivered (or queued) never went through supervisor
approval; set approval_status so list/can_send stay consistent after the new field.
"""

import frappe


def execute():
	for row in frappe.get_all(
		"DA Broadcast",
		fields=["name", "approval_status", "delivery_status"],
		limit=0,
	):
		if not row.delivery_status:
			continue
		if row.approval_status == "Approved":
			continue
		frappe.db.set_value(
			"DA Broadcast",
			row.name,
			"approval_status",
			"Approved",
			update_modified=False,
		)
