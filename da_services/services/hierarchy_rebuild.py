"""Rebuild the DA Hierarchy from the DA Registry: every node under the boss its record names.

A DA who logged in before their boss had a User was placed under the root. Their own node
now keeps Reports To (the boss's DA-ID), and the boss's login sync moves them under the boss
(da_registry_assignment_sync.adopt_waiting_reports). This module puts right a tree built
before that:

- ``rebuild_from_registry`` (long-queue job): re-reads every DA's record through the login
  sync, which fills Reports To and Status on their node, then runs ``relink_from_reports_to``.
- ``relink_from_reports_to``: moves each node whose Reports To names a User other than its
  current parent's, rebuilds the nested set once, and resyncs the hierarchy User Permissions.
- ``enqueue_rebuild``: the DA Hierarchy tree's "Rebuild from DA Registry" button (System
  Manager / OAN Administrator), through DA Hierarchy's ``rebuild_from_registry`` controller
  method. Nothing runs it on migrate.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils.nestedset import rebuild_tree

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root
from da_services.services import constants as C
from da_services.services import da_registry_assignment_sync as registry_sync
from da_services.services import hierarchy_user_permissions

HIERARCHY = "DA Hierarchy"
JOB_ID = "da_hierarchy_rebuild"
JOB_TIMEOUT_SECONDS = 2 * 60 * 60
REBUILD_ROLES = ("System Manager", C.ROLE_ADMIN)


def enqueue_rebuild() -> dict:
	"""Queue ``rebuild_from_registry`` (one at a time). System Manager / OAN Administrator."""
	frappe.only_for(REBUILD_ROLES)
	return {"queued": enqueue()}


def enqueue() -> bool:
	"""Queue the rebuild on the long queue; False when one is already queued."""
	job = frappe.enqueue(
		"da_services.services.hierarchy_rebuild.rebuild_from_registry",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id=JOB_ID,
		deduplicate=True,
		enqueue_after_commit=True,
	)
	return job is not None


def rebuild_from_registry() -> dict:
	"""Re-sync every User with a DA Registry ID from their record, then relink the tree.

	Each User is synced in its own savepoint and committed; a User whose sync fails is
	logged by the sync and counted, and the rest go on.
	"""
	users = frappe.get_all(
		"User",
		filters={"da_registry_id": ("is", "set")},
		fields=["name", "da_registry_id"],
		order_by="creation asc",
	)
	synced = failed = 0
	for user in users:
		if registry_sync.sync_user_assignments(user.name, user.da_registry_id.strip()) is None:
			failed += 1
		else:
			synced += 1
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit (one per User)
	result = {"synced": synced, "failed": failed, **relink_from_reports_to()}
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	return result


def relink_from_reports_to() -> dict:
	"""Move every node whose Reports To resolves to a User other than its parent's under that
	User's node. Returns ``{"moved": n, "unresolved": n}``.

	Unresolved: Reports To names no User yet (left where it is; the boss's login sync moves
	it later). A move that would put a node under its own team is skipped as unresolved too.
	"""
	ensure_root()
	nodes = frappe.get_all(
		HIERARCHY, fields=["name", "user", "reports_to", "parent_da_hierarchy", "is_group"]
	)
	parent = {n.name: n.parent_da_hierarchy for n in nodes}
	is_group = {n.name: n.is_group for n in nodes}
	waiting = [n for n in nodes if (n.reports_to or "").strip()]
	boss_of = dict(
		frappe.get_all(
			"User",
			filters={"username": ("in", sorted({n.reports_to.strip() for n in waiting}) or [""])},
			fields=["username", "name"],
			as_list=True,
		)
	)

	moved = 0
	unresolved: list[str] = []
	for node in waiting:
		boss = boss_of.get(node.reports_to.strip())
		if not boss or boss == node.user or _is_under(boss, node.name, parent):
			unresolved.append(f"{node.name} -> {node.reports_to}")
			continue
		if parent.get(node.name) == boss:
			continue
		if boss not in parent:  # the boss has a User but no node yet
			frappe.get_doc(
				{"doctype": HIERARCHY, "user": boss, "is_group": 1, "parent_da_hierarchy": ROOT}
			).insert(ignore_permissions=True)
			parent[boss], is_group[boss] = ROOT, 1
		if not is_group.get(boss):
			frappe.db.set_value(HIERARCHY, boss, "is_group", 1, update_modified=False)
			is_group[boss] = 1
		frappe.db.set_value(
			HIERARCHY, node.name, {"parent_da_hierarchy": boss, "old_parent": boss}, update_modified=False
		)
		parent[node.name] = boss
		moved += 1

	if moved:
		rebuild_tree(HIERARCHY)
		hierarchy_user_permissions.sync_all_user_permissions()
	if unresolved:
		frappe.log_error(
			title="DA Hierarchy rebuild: Reports To not resolved",
			message=_("{0} node(s) left in place:").format(len(unresolved)) + "\n" + "\n".join(unresolved),
		)
	return {"moved": moved, "unresolved": len(unresolved)}


def _is_under(node: str, ancestor: str, parent: dict[str, str | None]) -> bool:
	"""True when ``node`` sits somewhere under ``ancestor`` (walking ``parent`` up)."""
	seen = set()
	current = parent.get(node)
	while current and current not in seen:
		if current == ancestor:
			return True
		seen.add(current)
		current = parent.get(current)
	return False
