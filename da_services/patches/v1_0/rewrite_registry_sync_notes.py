"""Rewrite the old DA Registry sync note on existing rows to the current ``API_NOTE``.

The sync recognises the DA RBAC Assignments it created by ``notes == API_NOTE`` and ends them
when the registry moves the DA to another area. ``API_NOTE`` changed from "it is created from
api"; rows written before still carry the old text, so without this patch the sync would take
them for manual grants and leave the old area's grant active next to the new one. The DA Kebele
Assignment ``reason`` gets the same text, so both read alike.
"""

import frappe

from da_services.services.da_registry_assignment_sync import API_NOTE, KEBELE_ASSIGNMENT, RBAC

OLD_NOTE = "it is created from api"


def execute():
	for doctype, field in ((RBAC, "notes"), (KEBELE_ASSIGNMENT, "reason")):
		table = frappe.qb.DocType(doctype)
		(
			frappe.qb.update(table)
			.set(table[field], API_NOTE)
			.where(frappe.qb.functions("TRIM", table[field]) == OLD_NOTE)
		).run()
