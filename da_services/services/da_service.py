"""Development Agent listing service (DA-226).

DA listing with filters, search, paging and filter facets:
- list_agents / search_agents: every DA the registry returns
- list_my_team / my_team_tree: the signed-in user's team, read from the DA Hierarchy alone
  (Admin: the whole tree; a Supervisor: their Woreda; a manager: their reports; a DA: their
  boss's reports)
"""

from __future__ import annotations

from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import get_time, getdate

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ACTIVE, INACTIVE, ROOT
from da_services.integrations.da_registry.client import get_client
from da_services.integrations.da_registry.schemas import DAReference
from da_services.services import constants as C
from da_services.services import geo
from da_services.utils.permissions import granted_areas

# Filters the agent lists accept. Each takes one value or several (comma-separated).
FILTER_FIELDS = (
	"region",
	"woreda",
	"kebele",
	"active_status",
	"education_tier",
	"fayda_status",
	"approval_status",
	"specialisation",
)
# Filters of the My Team list: no active status, education tier or approval status there.
TEAM_FILTER_FIELDS = ("region", "woreda", "kebele", "fayda_status", "specialisation")
# The value a filter and a facet use for a DA with no area of that level (e.g. no Kebele posting).
UNASSIGNED = "unassigned"
# Geo levels cascade: a Woreda facet counts only the chosen Regions, a Kebele facet only the chosen Woredas.
_GEO_FIELDS = ("region", "woreda", "kebele")
_GEO_LABELS = {"region": "region_name", "woreda": "woreda_name", "kebele": "kebele_name"}


def split_values(value) -> list[str]:
	"""A filter value as a list: "a,b" or ["a", "b"] -> ["a", "b"]; None/"" -> []."""
	if not value:
		return []
	items = value if isinstance(value, list | tuple) else str(value).split(",")
	return [v.strip() for v in items if v and str(v).strip()]


def list_agents(
	*,
	woreda: str | None = None,
	kebele: str | None = None,
	region: str | None = None,
	fayda_status: str | None = None,
	active_status: str | None = None,
	education_tier: str | None = None,
	approval_status: str | None = None,
	search: str | None = None,
	limit: int = 50,
	start: int = 0,
) -> tuple[list[dict], int]:
	"""List Development Agents visible to the user, narrowed by the filters.

	Not scoped: every DA the registry returns, narrowed by the filters. Each filter takes one
	value or several (comma-separated). See search_agents for the facets.

	Example:
	    >>> agents, total = list_agents(woreda="ET04-W01", limit=20)
	    >>> print(f"Found {total} agents, showing {len(agents)}")
	"""
	result = search_agents(
		woreda=woreda,
		kebele=kebele,
		region=region,
		fayda_status=fayda_status,
		active_status=active_status,
		education_tier=education_tier,
		approval_status=approval_status,
		search=search,
		limit=limit,
		start=start,
	)
	return result["agents"], result["total"]


def search_agents(*, search: str | None = None, limit: int = 50, start: int = 0, **filters) -> dict:
	"""Every DA the registry returns, filtered, searched and paged, with the filter facets.

	Args:
	    search: Search by DA-ID or full name (case-insensitive partial match)
	    limit: Page size (default 50, max 500)
	    start: Offset for pagination (default 0)
	    **filters: Any of FILTER_FIELDS; one value or several (comma-separated)

	Returns:
	    {"agents": [...], "total": int, "facets": {field: [{"value", "label", "count"}]}}
	"""
	# Step 1: The registry's list (unscoped: restricting it is for later)
	all_das = get_client().list_das()

	# Steps 2-9: filter, search, sort, page, facets
	return _query(all_das, filters, search=search, limit=limit, start=start)


def _query(
	das,
	filters: dict,
	*,
	search: str | None,
	limit: int,
	start: int,
	fields: tuple[str, ...] = FILTER_FIELDS,
	to_dict=None,
) -> dict:
	"""Filter, search, sort and page a list of DAReference, and count the facets.

	fields: the filters (and facets) this list has; to_dict: how each DA is returned.
	"""
	to_dict = to_dict or _da_reference_to_list_dict
	wanted = {field: split_values(filters.get(field)) for field in fields}

	# Step 2: Apply search (DA-ID or name)
	if search:
		search_lower = search.lower().strip()
		das = [da for da in das if search_lower in da.da_id.lower() or search_lower in da.full_name.lower()]

	# Step 3: Facets of the searched list, before the filters narrow it
	facets = _facets(das, wanted)

	# Step 4: Apply filters (each field: any of its values)
	filtered_das = [da for da in das if all(_matches(da, f, v) for f, v in wanted.items() if v)]

	# Step 5: Sort by DA-ID (consistent ordering)
	filtered_das.sort(key=lambda da: da.da_id)

	# Step 6: Calculate total before pagination
	total = len(filtered_das)

	# Step 7: Apply pagination
	paginated_das = filtered_das[start : start + limit]

	# Step 8: Convert to dicts for API response, each with the portal User bound to the DA record
	# (a DA Hierarchy row carries its node's user)
	users = _users_of([da.da_id for da in paginated_das])
	agents = [
		{**to_dict(da), "user": getattr(da, "user", None) or users.get(da.da_id)} for da in paginated_das
	]

	return {"agents": agents, "total": total, "facets": facets}


def _users_of(da_ids: list[str]) -> dict[str, str]:
	"""DA-ID -> the portal User bound to it (User.username); DAs with no User are left out."""
	if not da_ids:
		return {}
	rows = frappe.get_all("User", filters={"username": ("in", da_ids)}, fields=["name", "username"])
	return {r.username: r.name for r in rows}


def _field_value(da, field: str) -> str:
	value = getattr(da, field, None)
	return value or (UNASSIGNED if field in _GEO_FIELDS else "")


def _matches(da, field: str, values: list[str]) -> bool:
	return _field_value(da, field) in values


def _facets(das, wanted: dict[str, list[str]]) -> dict[str, list[dict]]:
	"""Options for every filter, with how many DAs each would show.

	Region counts the whole list; Woreda only the chosen Regions; Kebele only the chosen Regions and
	Woredas. The status facets count the whole list.
	"""
	facets = {}
	scope = das
	for field in wanted:
		counts: dict[str, int] = {}
		labels: dict[str, str] = {}
		for da in scope if field in _GEO_FIELDS else das:
			value = _field_value(da, field)
			if not value:
				continue
			counts[value] = counts.get(value, 0) + 1
			label_attr = _GEO_LABELS.get(field)
			label = getattr(da, label_attr, None) if label_attr else None
			labels.setdefault(value, label or ("Unassigned" if value == UNASSIGNED else value))
		facets[field] = [
			{"value": v, "label": labels[v], "count": counts[v]}
			for v in sorted(counts, key=lambda v: (v == UNASSIGNED, labels[v].lower()))
		]
		if field in _GEO_FIELDS and wanted.get(field):
			scope = [da for da in scope if _matches(da, field, wanted[field])]
	return facets


# -- My team: the DA Hierarchy (who reports to whom) ---------------------------------------

HIERARCHY = "DA Hierarchy"
ADMIN_ROLES = frozenset({C.ROLE_ADMIN, "System Manager"})
# How the team was chosen: the whole tree, the caller's reports, the caller's boss's reports, or nobody.
TEAM_ALL = "all"
TEAM_REPORTS = "reports"
TEAM_PEERS = "peers"
TEAM_SELF = "self"
TEAM_NONE = "none"
# A Supervisor's list: the Development Agents posted to the Supervisor's Woreda(s).
TEAM_WOREDA = "woreda"
_NODE_FIELDS = [
	"name",
	"user",
	"full_name",
	"designation",
	"region",
	"zone",
	"woreda",
	"kebele",
	"is_group",
	"lft",
	"rgt",
]


def team_root(user: str) -> tuple[str, dict | None]:
	"""The DA Hierarchy node whose subtree is the user's team, and how it was chosen.

	- Admin (OAN Administrator / System Manager / Administrator): the root, the whole tree
	- someone with people under them: their own node (their reports, at every level)
	- someone with nobody under them (a DA): their boss's node (the boss's reports, them included)
	- a DA with no boss (placed straight under the root): their own node, so just them, never the
	  whole tree
	- no node, or an Inactive node: none
	"""
	if not user or user == "Guest":
		return TEAM_NONE, None
	if user == "Administrator" or set(frappe.get_roles(user)) & ADMIN_ROLES:
		return TEAM_ALL, frappe.db.get_value(HIERARCHY, ROOT, _NODE_FIELDS, as_dict=True)

	node = frappe.db.get_value(
		HIERARCHY, {"user": user}, [*_NODE_FIELDS, "parent_da_hierarchy", "status"], as_dict=True
	)
	if not node or node.status == INACTIVE:
		return TEAM_NONE, None
	if node.rgt - node.lft > 1:  # nested set: someone sits under this node
		return TEAM_REPORTS, node
	if not node.parent_da_hierarchy or node.parent_da_hierarchy == ROOT:
		return TEAM_SELF, node
	boss = frappe.db.get_value(HIERARCHY, node.parent_da_hierarchy, _NODE_FIELDS, as_dict=True)
	return TEAM_PEERS, boss


def _team_nodes(root: dict) -> list[dict]:
	"""Every user node under ``root`` (not ``root`` itself), with its status, top of the tree first."""
	return frappe.get_all(
		HIERARCHY,
		filters={"lft": (">", root.lft), "rgt": ("<", root.rgt), "user": ("is", "set")},
		fields=[*_NODE_FIELDS, "parent_da_hierarchy", "status"],
		order_by="lft asc",
	)


def _da_ids_of(users: list[str]) -> dict[str, str]:
	"""user -> DA-ID (User.username) for the users bound to a DA record."""
	if not users:
		return {}
	rows = frappe.get_all(
		"User",
		filters={"name": ("in", users), "username": ("is", "set")},
		fields=["name", "username"],
	)
	return {r.name: r.username for r in rows}


def list_my_team(
	*,
	search: str | None = None,
	limit: int = 50,
	start: int = 0,
	user: str | None = None,
	**filters,
) -> dict:
	"""List the Development Agents of the signed-in user's team, from the DA Hierarchy.

	The team is the DA nodes of the DA Hierarchy subtree under team_root(): the whole tree for
	an Admin, the caller's reports (every level) for someone with people under them, and the
	caller's boss's reports (the caller included) for a DA. A DA node has a user and a
	designation whose DA Position has Is Development Agent ticked. Every list is read from the
	DA Hierarchy alone, with no DA Registry call: see _hierarchy_das for the row fields.

	Args:
	    search: Search by DA-ID or full name (case-insensitive partial match)
	    limit: Page size (default 50, max 500)
	    start: Offset for pagination (default 0)
	    user: The caller; defaults to the session user
	    **filters: Any of TEAM_FILTER_FIELDS; one value or several (comma-separated)

	Each agent has the _da_reference_to_team_dict fields: no active status, education tier or
	approval status. Each also has check_in / check_out for the site day: the first Punch In and
	last Punch Out of today on DA Attendance Punch, joined on the agent's User (``user``);
	null when the DA has not punched today (or has no bound User). Each also has farmer_count:
	the ``farmer_count`` of the agent's DA Hierarchy node (set daily by the hierarchy farmer
	count sync), null when the agent has no bound User or no node.

	A Supervisor gets an area instead of a subtree: every DA node in their Woreda (team
	"woreda"); the Woreda is the one on their DA Hierarchy node, else their DA Woreda User
	Permissions.

	Someone with nobody under them gets their boss's Development Agents, them included (team
	"peers"), or just themselves with no boss (team "self").

	Returns:
	    {"team": "all" | "woreda" | "reports" | "peers" | "self" | "none", "root": {node} | None,
	     "areas": [codes], "agents": [...], "total": int, "facets": {...}}
	    areas: the Woreda codes for "woreda", else [].
	    reports_to: the caller's boss in the DA Hierarchy (their parent node), None at the top.

	Example:
	    >>> team = list_my_team(limit=20)
	    >>> print(f"{team['total']} agents under {team['root']['name']}")
	"""
	user = user or frappe.session.user

	# Step 1: The node whose subtree is the team
	team, root = team_root(user)

	# Step 2: The team's DAs, from the DA Hierarchy alone: every DA node for an Admin, the DA
	# nodes of a Supervisor's Woreda, the DA's own node with no boss, else the DA nodes under root
	areas: list[str] = []
	if team == TEAM_ALL:
		team_das = _hierarchy_das({})
	elif C.ROLE_SUPERVISOR in frappe.get_roles(user):
		root = _own_node(user)
		areas = _own_woredas(user, root)
		team = TEAM_WOREDA
		team_das = _hierarchy_das({"woreda": ("in", areas)}) if areas else []
	elif team == TEAM_SELF:
		team_das = _hierarchy_das({"name": root.name})
	elif root:
		team_das = _hierarchy_das({"lft": (">", root.lft), "rgt": ("<", root.rgt)})
	else:
		team_das = []

	# Steps 3-9: filter, search, sort, page, facets
	result = _query(
		team_das,
		filters,
		search=search,
		limit=limit,
		start=start,
		fields=TEAM_FILTER_FIELDS,
		to_dict=_da_reference_to_team_dict,
	)

	# Today's check-in / check-out for this page only, joined on the agent's User (``user``).
	add_today_punches(result["agents"])
	by_user = {a["user"]: a for a in result["agents"] if a.get("user")}

	# farmer_count of each agent's DA Hierarchy node (named after its user) for this page;
	# null when the agent has no bound User or no node.
	counts = {}
	if by_user:
		counts = dict(
			frappe.get_all(
				"DA Hierarchy",
				filters={"name": ("in", list(by_user))},
				fields=["name", "farmer_count"],
				as_list=True,
			)
		)
	for agent in result["agents"]:
		agent["farmer_count"] = counts.get(agent.get("user"))

	return {
		"team": team,
		"root": _node_summary(root),
		"areas": areas,
		"reports_to": _node_summary(_boss_of(user)),
		**result,
	}


def _boss_of(user: str) -> dict | None:
	"""The node the user reports to in the DA Hierarchy; None with no node or straight under the root."""
	parent = frappe.db.get_value(HIERARCHY, {"user": user}, "parent_da_hierarchy")
	if not parent or parent == ROOT:
		return None
	return frappe.db.get_value(HIERARCHY, parent, _NODE_FIELDS, as_dict=True)


def _own_node(user: str) -> dict | None:
	"""The user's own DA Hierarchy node."""
	return frappe.db.get_value(HIERARCHY, {"user": user}, _NODE_FIELDS, as_dict=True)


def _own_woredas(user: str, node: dict | None) -> list[str]:
	"""A Supervisor's Woredas: their DA Hierarchy node, else their DA Woreda User Permissions."""
	if node and node.woreda:
		return [node.woreda]
	return sorted(granted_areas(user)["woredas"])


POSITION = "DA Position"
# The DA Record fields of a DA Hierarchy node, for the My Teams list.
_DA_RECORD_FIELDS = ["fayda_id", "specialisation", "mobile_number"]


@dataclass(frozen=True)
class _NodeDA(DAReference):
	"""A DA Hierarchy node as a DAReference, with the node's user."""

	user: str | None = None


def add_today_punches(agents: list[dict]) -> None:
	"""Set ``check_in`` / ``check_out`` on each agent dict for the site day: the first Punch In and
	the last Punch Out of today on DA Attendance Punch, joined on the agent's ``user``
	(``HH:MM:SS``, or None). Read with ``frappe.get_list``, so the caller's permissions apply."""
	by_user = {a["user"]: a for a in agents if a.get("user")}
	for agent in agents:
		agent["check_in"] = None
		agent["check_out"] = None
	if not by_user:
		return
	# Asc order: the first Punch In wins; every Punch Out overwrites, so the last one wins.
	punches = frappe.get_list(
		"DA Attendance Punch",
		filters={"user": ("in", list(by_user)), "punched_date": getdate()},
		fields=["user", "action", "punched_time"],
		order_by="punched_time asc, creation asc",
		limit=0,
	)
	for punch in punches:
		agent = by_user.get(punch.user)
		if agent is None or punch.punched_time in (None, ""):
			continue
		if punch.action == "Punch In" and agent["check_in"] is None:
			agent["check_in"] = get_time(punch.punched_time).strftime("%H:%M:%S")
		elif punch.action == "Punch Out":
			agent["check_out"] = get_time(punch.punched_time).strftime("%H:%M:%S")


def development_agent_positions() -> list[str]:
	"""The active DA Position codes with Is Development Agent ticked (set in Desk, never by the
	sync). An inactive position (switched off, or gone from Master Data) counts for nobody."""
	return frappe.get_all(POSITION, filters={"is_development_agent": 1, "is_active": 1}, pluck="name")


def user_designation(user: str | None) -> str | None:
	"""The DA Position code on ``user``'s DA Hierarchy node; None with no node, an Inactive node
	(as elsewhere, an Inactive node counts as none) or no designation."""
	if not user:
		return None
	return (
		frappe.db.get_value("DA Hierarchy", {"user": user, "status": ("!=", INACTIVE)}, "designation") or None
	)


def is_development_agent_user(user: str | None) -> bool:
	"""Whether ``user``'s designation is an active DA Position with Is Development Agent ticked."""
	designation = user_designation(user)
	return bool(designation) and designation in development_agent_positions()


def list_hierarchy_da_geo(
	*,
	region: str | list[str] | None = None,
	zone: str | list[str] | None = None,
	woreda: str | list[str] | None = None,
	kebele: str | list[str] | None = None,
	limit: int | None = None,
	start: int = 0,
) -> list[dict]:
	"""Development Agent nodes from DA Hierarchy with geo fields (same rules as ``list_da_agents``).

	Permission-aware ``frappe.get_list``: DocPerm + User Permissions. Root excluded. Empty
	``development_agent_positions()`` → no rows. Optional ``limit``/``start`` bound the list;
	omit ``limit`` to walk all matching rows.
	"""
	positions = development_agent_positions()
	if not positions:
		return []
	filters: dict = {"name": ("!=", ROOT), "designation": ("in", positions), "status": ACTIVE}
	for field, value in (
		("region", region),
		("zone", zone),
		("woreda", woreda),
		("kebele", kebele),
	):
		values = value if isinstance(value, list) else split_values(value)
		if values:
			filters[field] = ("in", values)
	if limit is not None:
		return frappe.get_list(
			HIERARCHY,
			filters=filters,
			fields=["name", "region", "zone", "woreda", "kebele"],
			order_by="name asc",
			offset=max(start, 0),
			limit=limit,
		)
	rows: list[dict] = []
	offset = max(start, 0)
	page = 500
	while True:
		chunk = frappe.get_list(
			HIERARCHY,
			filters=filters,
			fields=["name", "region", "zone", "woreda", "kebele"],
			order_by="name asc",
			offset=offset,
			limit=page,
		)
		rows.extend(chunk)
		if len(chunk) < page:
			break
		offset += page
	return rows


def _hierarchy_das(filters: dict) -> list[DAReference]:
	"""The DA nodes of the DA Hierarchy matching ``filters``, as DAReference rows for _query.

	A DA node is Active, has a user and a designation whose DA Position has Is Development
	Agent ticked; with no such position nobody is listed. Where the node sits in the tree (people under it
	or not) does not matter.

	DA-ID is the node user's ``username`` (empty without one); Fayda ID, Specialisation (a
	DA_SPECIALISATION code) and the mobile number (phone) are the node's DA Record fields,
	filled from the DA Registry by services/da_registry_assignment_sync.py; position is the
	node's designation (a DA_POSITION code); region / zone / woreda / kebele names come from
	the geo masters. farmer_count is added by list_my_team from the same nodes.
	"""
	positions = development_agent_positions()
	if not positions:
		return []
	nodes = frappe.get_all(
		HIERARCHY,
		filters={**filters, "user": ("is", "set"), "designation": ("in", positions), "status": ACTIVE},
		fields=[*_NODE_FIELDS, *_DA_RECORD_FIELDS],
		order_by="lft asc",
		limit_page_length=0,
	)
	da_ids = _da_ids_of([n.user for n in nodes if n.user])
	names = _area_names(nodes)
	return [
		_NodeDA(
			user=n.user,
			da_id=da_ids.get(n.user) or "",
			full_name=n.full_name or n.user or n.name,
			active_status="",
			approval_status="",
			region=n.region,
			zone=n.zone,
			woreda=n.woreda,
			kebele=n.kebele,
			region_name=names.get(("region", n.region)),
			zone_name=names.get(("zone", n.zone)),
			woreda_name=names.get(("woreda", n.woreda)),
			kebele_name=names.get(("kebele", n.kebele)),
			phone=n.mobile_number,
			position=n.designation,
			specialisation=n.specialisation,
			fayda_id=n.fayda_id,
		)
		for n in nodes
	]


def _area_names(nodes: list[dict]) -> dict[tuple[str, str], str]:
	"""(level, code) -> the area's name in its geo master, for the areas on ``nodes``."""
	names = {}
	for level, doctype in geo.LEVEL_DOCTYPE.items():
		codes = {n[level] for n in nodes if n.get(level)}
		if not codes:
			continue
		rows = frappe.get_all(
			doctype,
			filters={"name": ("in", list(codes))},
			fields=["name", geo.NAME_FIELD[doctype]],
			as_list=True,
		)
		names.update({(level, code): name for code, name in rows if name})
	return names


def my_team_tree(user: str | None = None) -> dict:
	"""The signed-in user's team as a tree: team_root() and everyone under it, by reporting line.

	Each node: {name, user, full_name, designation, region, zone, woreda, kebele, is_group,
	da_id, reports: [...]}; da_id is the user's DA-ID when they have one. An Inactive node is
	left out, and the people under it hang from its nearest Active node above.

	Returns:
	    {"team": "all" | "reports" | "peers" | "self" | "none", "tree": {node} | None}
	"""
	user = user or frappe.session.user

	# Step 1: The node whose subtree is the team
	team, root = team_root(user)
	if not root:
		return {"team": team, "tree": None}

	# Step 2: Its subtree, top first, and the DA-IDs of its users
	nodes = _team_nodes(root)
	active = [n for n in nodes if n.status != INACTIVE]
	da_ids = _da_ids_of([n.user for n in active] + ([root.user] if root.user else []))

	# Step 3: Hang every node under its parent
	tree = {**_node_summary(root), "da_id": da_ids.get(root.user), "reports": []}
	by_name = {root.name: tree}
	for n in nodes:  # lft order: a parent always comes before its children
		if n.status == INACTIVE:
			# Not shown: whoever is under it goes to the node it would have hung from.
			by_name[n.name] = by_name.get(n.parent_da_hierarchy)
			continue
		item = {**_node_summary(n), "da_id": da_ids.get(n.user), "reports": []}
		by_name[n.name] = item
		parent = by_name.get(n.parent_da_hierarchy)
		if parent is not None:
			parent["reports"].append(item)
	return {"team": team, "tree": tree}


def _node_summary(node: dict | None) -> dict | None:
	if not node:
		return None
	return {
		"name": node.name,
		"user": node.user,
		"full_name": node.full_name,
		"designation": node.designation,
		"region": node.region,
		"zone": node.zone,
		"woreda": node.woreda,
		"kebele": node.kebele,
		"is_group": bool(node.is_group),
	}


def _da_reference_to_list_dict(da_ref) -> dict:
	"""Convert DAReference to list item dict for API response (GET /agents)."""
	return {
		**_da_reference_to_team_dict(da_ref),
		"active_status": da_ref.active_status,
		"approval_status": da_ref.approval_status,
		"education_tier": da_ref.education_tier,
	}


def _da_reference_to_team_dict(da_ref) -> dict:
	"""A DAReference as a My Team list item: no active status, education tier or approval status."""
	return {
		"da_id": da_ref.da_id,
		"full_name": da_ref.full_name,
		"region": da_ref.region,
		"zone": da_ref.zone,
		"woreda": da_ref.woreda,
		"kebele": da_ref.kebele,
		"fayda_status": da_ref.fayda_status,
		"phone": da_ref.phone,
		"specialisation": da_ref.specialisation,
		"joined_at": da_ref.joined_at,
		"farmer_count": da_ref.farmer_count,
		# Master registry columns: Fayda ID, position, and the posting by name
		"fayda_id": da_ref.fayda_id,
		"position": da_ref.position,
		"region_name": da_ref.region_name,
		"zone_name": da_ref.zone_name,
		"woreda_name": da_ref.woreda_name,
		"kebele_name": da_ref.kebele_name,
	}
