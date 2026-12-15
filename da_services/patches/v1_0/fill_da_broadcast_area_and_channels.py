"""Fill the area, recipient group and channel fields on the DA Broadcast rows sent before they existed.

Every earlier broadcast went In-App to Development Agents. Its area comes from the Scope / Scope
Value pair it was stored with: those fields are gone from the DocType, but Frappe keeps the columns,
so they are read from the table. A site created after the removal never had them and has nothing
to carry over.
"""

import frappe

from da_services.services import notifications


def execute():
	if not frappe.db.has_column("DA Broadcast", "scope"):
		return
	broadcast = frappe.qb.DocType("DA Broadcast")
	rows = (
		frappe.qb.from_(broadcast)
		.select(broadcast.name, broadcast.scope, broadcast.scope_value)
		.run(as_dict=True)
	)
	for row in rows:
		frappe.db.set_value(
			"DA Broadcast",
			row.name,
			{
				**notifications.broadcast_area(row.scope or "all", row.scope_value),
				"recipient_group": notifications.BROADCAST_GROUPS[0],
				"in_app": 1,
			},
			update_modified=False,
		)
