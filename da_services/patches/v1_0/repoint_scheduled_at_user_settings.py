"""Point saved list settings at ``scheduled_date`` instead of the retired ``scheduled_at``.

DA Visit and DA Gathering dropped ``scheduled_at``. Users whose List / Report view was sorted
or showed columns by it still have it in ``__UserSettings``; Desk then sends
``order_by=scheduled_at`` and the list fails with "You do not have permission to access field:
DA Visit.scheduled_at". Rewrite those settings to ``scheduled_date`` so each user keeps the
rest of their view (filters, columns, sort order).
"""

import frappe
from frappe.model.utils.user_settings import clear_user_settings_cache

DOCTYPES = ("DA Visit", "DA Gathering")
OLD, NEW = "scheduled_at", "scheduled_date"


def execute():
	settings = frappe.qb.Table("__UserSettings")
	for doctype in DOCTYPES:
		rows = (
			frappe.qb.from_(settings)
			.select(settings.user, settings.data)
			.where((settings.doctype == doctype) & settings.data.like(f"%{OLD}%"))
		).run(as_dict=True)
		for row in rows:
			(
				frappe.qb.update(settings)
				.set(settings.data, row.data.replace(OLD, NEW))
				.where((settings.doctype == doctype) & (settings.user == row.user))
			).run()
		# Cached copies are written back to the table by sync_user_settings; drop them.
		clear_user_settings_cache(doctype)
