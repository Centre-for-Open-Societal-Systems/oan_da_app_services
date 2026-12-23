"""Queue one rebuild of the DA Hierarchy from the DA Registry (services/hierarchy_rebuild.py).

Nodes made before Reports To and Status were kept sit under the root when the DA logged in
before their boss. The job re-reads every DA's record and moves each node under its boss.
Only queued here, so migrate makes no registry call; a failure to queue is logged, and the
rebuild can be run again from the DA Hierarchy tree.
"""

import frappe

from da_services.services import hierarchy_rebuild


def execute():
	if not frappe.db.exists("User", {"da_registry_id": ("is", "set")}):
		return
	try:
		hierarchy_rebuild.enqueue()
	except Exception:
		frappe.log_error(title="DA Hierarchy rebuild could not be queued")
