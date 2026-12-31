"""Backfill scheduled_date / scheduled_time from the retired scheduled_at column.

DA Visit and DA Gathering replaced ``scheduled_at`` (Datetime) with ``scheduled_date`` (Date)
and ``scheduled_time`` (Time). Model sync keeps the old column, so copy it across once; rows
that already have a ``scheduled_date`` are left as they are.
"""

import frappe
from frappe.query_builder.functions import Cast_


def execute():
	for doctype in ("DA Visit", "DA Gathering"):
		if not frappe.db.has_column(doctype, "scheduled_at"):
			continue
		table = frappe.qb.DocType(doctype)
		(
			frappe.qb.update(table)
			.set(table.scheduled_date, Cast_(table.scheduled_at, "date"))
			.set(table.scheduled_time, Cast_(table.scheduled_at, "time"))
			.where(table.scheduled_at.isnotnull() & table.scheduled_date.isnull())
		).run()
