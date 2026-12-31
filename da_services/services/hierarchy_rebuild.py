"""Daily DA Hierarchy sync from the DA Registry, sized for some 200,000 nodes.

Every User with a DA Registry ID (``User.da_registry_id``, the registry's record id) has a
DA Hierarchy node made by the login sync (services/da_registry_assignment_sync.py). This
module keeps those nodes in step with the registry every day, and is also what the tree's
"Rebuild from DA Registry" button runs:

1. ``sync_hierarchy_scheduled`` (Scheduled Job Type, ``daily_long``) or ``enqueue_rebuild``
   (the tree button) queue the dispatcher, one at a time.
2. ``run_hierarchy_sync`` (dispatcher): signs the Master Data Sync account in once and shares
   its tokens through ``frappe.cache`` (``TOKEN_CACHE_KEY``), splits the Users into chunks of
   ``CHUNK_SIZE`` by name, and starts ``MAX_PARALLEL_CHUNK_JOBS`` chunk jobs. Each finished
   chunk job queues the next chunk, so the queue never holds more than that many.
3. ``run_chunk``: reads the chunk's records (``get_subject_record``, ``FETCH_WORKERS`` at a
   time) and writes only the node fields that changed, with no document save (no tree or
   permission work per node). A node whose status changed has its user's User Permissions
   resynced; a User with no node yet gets one through the login sync's ``_ensure_hierarchy``.
   A record that cannot be read is counted, and named in one Error Log per chunk.
4. The last chunk queues ``finish_run``: ``relink_from_reports_to`` moves every node whose
   Reports To names another boss, recomputes the nested set in memory and writes only the
   nodes whose ``lft`` / ``rgt`` changed, then resyncs the User Permissions of the users
   whose team changed.

The RBAC and Kebele assignments are not touched: the login sync keeps those.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import frappe
from frappe import _
from frappe.utils import cint

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT, ensure_root, node_title
from da_services.integrations.sso import SSOLoginError, SSOLoginResult
from da_services.services import constants as C
from da_services.services import da_registry_assignment_sync as registry_sync
from da_services.services import hierarchy_user_permissions, utils

HIERARCHY = "DA Hierarchy"
REBUILD_ROLES = ("System Manager", C.ROLE_ADMIN)

DISPATCH_JOB = "da_services.services.hierarchy_rebuild.run_hierarchy_sync"
CHUNK_JOB = "da_services.services.hierarchy_rebuild.run_chunk"
FINISH_JOB = "da_services.services.hierarchy_rebuild.finish_run"
DISPATCH_JOB_ID = "da_hierarchy_rebuild"

CHUNK_SIZE = 500  # Users per chunk job: 200,000 DAs make 400 chunks
MAX_PARALLEL_CHUNK_JOBS = 10
FETCH_WORKERS = 8  # registry reads at a time inside one chunk job
DISPATCH_TIMEOUT_SECONDS = 30 * 60
CHUNK_TIMEOUT_SECONDS = 60 * 60
FINISH_TIMEOUT_SECONDS = 2 * 60 * 60
RUN_TTL_SECONDS = 24 * 60 * 60
TOKEN_TTL_SECONDS = 25 * 60
TOKEN_CACHE_KEY = "hierarchy_rebuild:registry_tokens"
LOGGED_FAILURES = 50  # failures named in one Error Log
CHUNK_SEPARATOR = "\x1f"

# DA Hierarchy fields this sync keeps, besides the HIERARCHY_FIELDS of the login sync.
RECORD_FIELDS = ("fayda_id", "mobile_number", "specialisation", "reports_to", "status")


# ---------------------------------------------------------------- entry points


def sync_hierarchy_scheduled() -> None:
	"""Scheduled Job Type (``daily_long``): queue the dispatcher."""
	enqueue()


def enqueue_rebuild() -> dict:
	"""The tree's "Rebuild from DA Registry": queue the same run. System Manager / OAN Administrator."""
	frappe.only_for(REBUILD_ROLES)
	return {"queued": enqueue()}


def enqueue() -> bool:
	"""Queue the dispatcher on the long queue; False when one is already queued."""
	job = frappe.enqueue(
		DISPATCH_JOB,
		queue="long",
		timeout=DISPATCH_TIMEOUT_SECONDS,
		job_id=DISPATCH_JOB_ID,
		deduplicate=True,
		enqueue_after_commit=True,
	)
	return job is not None


# ---------------------------------------------------------------- run


def run_hierarchy_sync() -> None:
	"""Dispatcher: sign in once, split the Users into chunks, start the first chunk jobs.

	Logs the error, and fails the job, when the run cannot start (settings, login).
	"""
	try:
		RegistryReader().sign_in()  # fail fast, and share the tokens with the chunk jobs
	except (SSOLoginError, utils.StaffAPIError) as exc:
		frappe.log_error(title="DA Hierarchy registry sync skipped", message=str(exc))
		raise

	chunks = _chunks()
	run_id = frappe.generate_hash(length=12)
	if not chunks:
		_enqueue_finish(run_id)
		return
	_start_run(run_id, chunks)
	for _slot in range(min(MAX_PARALLEL_CHUNK_JOBS, len(chunks))):
		_enqueue_next_chunk(run_id)
	frappe.logger("da_services").info({"hierarchy_rebuild": {"run_id": run_id, "chunks": len(chunks)}})


def run_chunk(first: str, last: str, run_id: str) -> None:
	"""Chunk job: sync the Users named ``first`` to ``last``, then queue the run's next chunk."""
	try:
		users = frappe.get_all(
			"User",
			filters={"name": ("between", [first, last]), "da_registry_id": ("is", "set")},
			fields=["name", "da_registry_id"],
			order_by="name asc",
		)
		stats = sync_chunk(users)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.logger("da_services").info({"hierarchy_rebuild": {"run_id": run_id, "first": first, **stats}})
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="DA Hierarchy registry sync: chunk failed",
			message=f"{first} .. {last}\n\n{frappe.get_traceback()}",
		)
	finally:
		try:
			_enqueue_next_chunk(run_id)
		finally:
			_chunk_done(run_id)


def finish_run(run_id: str | None = None) -> dict:
	"""Last step of a run: put every node under the boss its Reports To names."""
	result = relink_from_reports_to()
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
	frappe.logger("da_services").info({"hierarchy_rebuild": {"run_id": run_id, **result}})
	return result


# ---------------------------------------------------------------- one chunk


def sync_chunk(users: list[dict], reader: RegistryReader | None = None) -> dict:
	"""Sync the nodes of ``users`` (``name``, ``da_registry_id``) from their registry records.

	Returns counts: ``read``, ``updated``, ``created``, ``unchanged``, ``failed``.
	"""
	stats = {"read": 0, "updated": 0, "created": 0, "unchanged": 0, "failed": 0}
	if not users:
		return stats
	reader = reader or RegistryReader()
	records, failures = reader.read_many({u.name: u.da_registry_id.strip() for u in users})
	stats["read"] = len(records)

	positions = set(frappe.get_all("DA Position", pluck="name"))
	fields = [*registry_sync.HIERARCHY_FIELDS, *RECORD_FIELDS, "full_name", "title"]
	nodes = {
		n.user: n
		for n in frappe.get_all(
			HIERARCHY, filters={"user": ("in", list(records) or [""])}, fields=["name", "user", *fields]
		)
	}
	for user, record in records.items():
		node = nodes.get(user)
		if node is None:
			try:
				registry_sync._ensure_hierarchy(user, record)
				stats["created"] += 1
			except Exception as exc:
				failures[user] = repr(exc)
			continue
		changes = _changes(node, _wanted_values(record, positions, node))
		if not changes:
			stats["unchanged"] += 1
			continue
		frappe.db.set_value(HIERARCHY, node.name, changes)
		stats["updated"] += 1
		if "status" in changes:
			hierarchy_user_permissions.sync_user_permissions(user)

	stats["failed"] = len(failures)
	if failures:
		named = "\n".join(f"{user}: {error}" for user, error in list(failures.items())[:LOGGED_FAILURES])
		frappe.log_error(
			title="DA Hierarchy registry sync: records not synced",
			message=_("{0} of {1} User(s) not synced:").format(len(failures), len(users)) + "\n" + named,
		)
	return stats


def _wanted_values(record: dict, positions: set[str], node) -> dict:
	"""The node's fields as the record says them, by the login sync's rules."""
	values = {
		field: registry_sync._code(record, key) for field, key in registry_sync.HIERARCHY_FIELDS.items()
	}
	if values["designation"] not in positions:
		values["designation"] = None
	values.update(registry_sync._da_record_values(record))
	values["reports_to"] = registry_sync._code(record, "reports_to")
	values["status"] = registry_sync._node_status(record) or node.status
	values["title"] = node_title(node.full_name, values["designation"]) or node.name
	return values


def _changes(node, wanted: dict) -> dict:
	return {field: value for field, value in wanted.items() if (node.get(field) or None) != (value or None)}


class RegistryReader:
	"""DA Registry records (``get_subject_record``), read with the Master Data Sync account's
	tokens, which every chunk job shares through ``frappe.cache``."""

	def __init__(self, login=None):
		self._login = login
		self._tokens: SSOLoginResult | None = None
		settings = frappe.get_cached_doc(utils.SETTINGS_DOCTYPE)
		self._register_id = (settings.get("da_registry_form_register_id") or "").strip()
		self._domain = settings.get("da_registry_domain")
		self._timeout = cint(settings.get("da_registry_timeout_seconds")) or 20

	def sign_in(self) -> None:
		self._get_tokens()

	def read_many(self, record_ids: dict[str, str]) -> tuple[dict[str, dict], dict[str, str]]:
		"""``{user: record}`` and ``{user: error}`` for ``{user: record id}``.

		The worker threads only read: they have no site context, so they cannot sign in or
		use ``frappe.cache``. Reads refused for an expired token are tried once more here,
		after one new sign-in in this (the job's) thread.
		"""
		self._get_tokens()
		records, failures, refused = self._read_all(list(record_ids), record_ids)
		if refused:
			self._refresh_tokens()
			retried, failed_again, still_refused = self._read_all(refused, record_ids)
			records.update(retried)
			failures.update(failed_again)
			failures.update({user: "token refused twice" for user in still_refused})
		return records, failures

	def _read_all(self, users: list[str], record_ids: dict[str, str]):
		"""Read ``users`` in worker threads: (records, failures, users refused as unauthorized)."""
		base_url = utils.base_url_from_domain(self._domain, "DA Registry Domain")
		tokens = self._tokens

		def read(user):
			try:
				record = utils.post_staff_api(
					base_url + registry_sync.GET_SUBJECT_RECORD,
					{"subject_register_id": self._register_id, "subject_record_id": record_ids[user]},
					tokens=tokens,
					action="get the DA Registry record",
					timeout=self._timeout,
				)
				return user, record, None
			except utils.StaffAPIError as exc:
				return user, None, "unauthorized" if exc.kind == "unauthorized" else repr(exc)
			except Exception as exc:
				return user, None, repr(exc)

		records, failures, refused = {}, {}, []
		with ThreadPoolExecutor(max_workers=max(1, min(FETCH_WORKERS, len(users)))) as pool:
			for user, record, error in pool.map(read, users):
				if error == "unauthorized":
					refused.append(user)
				elif error is None and isinstance(record, dict) and record:
					records[user] = record
				else:
					failures[user] = error or "empty record"
		return records, failures, refused

	def _get_tokens(self) -> SSOLoginResult:
		if self._tokens is None:
			cached = frappe.cache.get_value(TOKEN_CACHE_KEY, expires=True, use_local_cache=False)
			self._tokens = _tokens_from(cached) if cached else self._sign_in()
		return self._tokens

	def _refresh_tokens(self) -> None:
		"""New tokens after ours were refused: another job's newer shared ones, else a sign-in."""
		cached = frappe.cache.get_value(TOKEN_CACHE_KEY, expires=True, use_local_cache=False)
		if cached and cached[0] != self._tokens.access_token:
			self._tokens = _tokens_from(cached)
		else:
			self._tokens = self._sign_in()

	def _sign_in(self) -> SSOLoginResult:
		tokens = utils.sync_account_login(
			also_required={
				"DA Registry Domain": self._domain,
				"DA Registry Form Register ID": self._register_id,
			},
			login=self._login,
		)
		frappe.cache.set_value(
			TOKEN_CACHE_KEY, (tokens.access_token, tokens.csrf_token), expires_in_sec=TOKEN_TTL_SECONDS
		)
		return tokens


def _tokens_from(cached) -> SSOLoginResult:
	return SSOLoginResult(access_token=cached[0], csrf_token=cached[1], user={})


# ---------------------------------------------------------------- relink


def relink_from_reports_to() -> dict:
	"""Move every node whose Reports To resolves to a User other than its parent's under that
	User's node; then rebuild the nested set and resync the User Permissions of the users
	whose team changed. Returns ``{"moved": n, "unresolved": n}``.

	Unresolved: Reports To names no User yet (left in place; the boss's login sync moves it
	later), or the move would put a node under its own team.
	"""
	ensure_root()
	nodes = frappe.get_all(
		HIERARCHY, fields=["name", "user", "reports_to", "parent_da_hierarchy", "is_group"]
	)
	parent = {n.name: n.parent_da_hierarchy for n in nodes}
	is_group = {n.name: n.is_group for n in nodes}
	waiting = [n for n in nodes if (n.reports_to or "").strip()]
	boss_of = {}
	if waiting:
		boss_of = dict(
			frappe.get_all(
				"User", filters={"username": ("is", "set")}, fields=["username", "name"], as_list=True
			)
		)

	moved: list[str] = []
	touched_parents: set[str] = set()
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
		touched_parents.update(p for p in (parent.get(node.name), boss) if p)
		frappe.db.set_value(
			HIERARCHY, node.name, {"parent_da_hierarchy": boss, "old_parent": boss}, update_modified=False
		)
		parent[node.name] = boss
		moved.append(node.name)

	if moved:
		rebuild_nested_set(parent)
		users = set(moved)
		for p in touched_parents:
			users |= hierarchy_user_permissions.users_above(p)
		hierarchy_user_permissions.sync_users(users)
	if unresolved:
		frappe.log_error(
			title="DA Hierarchy registry sync: Reports To not resolved",
			message=_("{0} node(s) left in place; the first {1}:").format(len(unresolved), LOGGED_FAILURES)
			+ "\n"
			+ "\n".join(unresolved[:LOGGED_FAILURES]),
		)
	return {"moved": len(moved), "unresolved": len(unresolved)}


def rebuild_nested_set(parent: dict[str, str | None]) -> int:
	"""Recompute ``lft`` / ``rgt`` for the whole tree from ``{node: parent}`` in memory, and
	write only the nodes whose values changed. Returns how many were written.

	Frappe's ``rebuild_tree`` runs two queries per node (some 400,000 for 200,000 nodes);
	this reads the tree once and writes in bulk. Children go by name, as there.
	"""
	children: dict[str | None, list[str]] = {}
	for name, p in parent.items():
		children.setdefault(p or None, []).append(name)
	for names in children.values():
		names.sort()

	wanted: dict[str, list[int]] = {}
	counter = 1
	for root in children.get(None, []):
		stack = [(root, False)]
		while stack:  # iterative depth-first: no recursion limit on a deep tree
			name, closing = stack.pop()
			if closing:
				wanted[name][1] = counter
			else:
				wanted[name] = [counter, 0]
				stack.append((name, True))
				stack.extend((child, False) for child in reversed(children.get(name, [])))
			counter += 1

	current = {n.name: (n.lft, n.rgt) for n in frappe.get_all(HIERARCHY, fields=["name", "lft", "rgt"])}
	updates = {
		name: {"lft": lft, "rgt": rgt}
		for name, (lft, rgt) in wanted.items()
		if current.get(name) != (lft, rgt)
	}
	if updates:
		frappe.db.bulk_update(HIERARCHY, updates, chunk_size=500, update_modified=False)
	return len(updates)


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


# ---------------------------------------------------------------- run state (Redis)


def _chunks() -> list[str]:
	"""``first<sep>last`` User names of each chunk of ``CHUNK_SIZE``, in name order."""
	names = frappe.get_all(
		"User", filters={"da_registry_id": ("is", "set")}, pluck="name", order_by="name asc"
	)
	return [
		f"{names[i]}{CHUNK_SEPARATOR}{names[min(i + CHUNK_SIZE, len(names)) - 1]}"
		for i in range(0, len(names), CHUNK_SIZE)
	]


def _run_name(run_id: str, part: str) -> str:
	"""The run's Redis key as RedisWrapper's list methods take it (they add the site prefix)."""
	return f"hierarchy_rebuild:{run_id}:{part}"


def _run_key(run_id: str, part: str) -> bytes:
	"""The run's Redis key with the site prefix, for the plain redis calls."""
	return frappe.cache.make_key(_run_name(run_id, part))


def _start_run(run_id: str, chunks: list[str]) -> None:
	todo, pending = _run_key(run_id, "todo"), _run_key(run_id, "pending")
	pipe = frappe.cache.pipeline()
	pipe.rpush(todo, *chunks)
	pipe.expire(todo, RUN_TTL_SECONDS)
	pipe.set(pending, len(chunks), ex=RUN_TTL_SECONDS)
	pipe.execute()


def _enqueue_next_chunk(run_id: str) -> None:
	"""Queue the run's next chunk. One still queued from an earlier run counts as done."""
	while chunk := frappe.cache.lpop(_run_name(run_id, "todo")):
		chunk = chunk.decode() if isinstance(chunk, bytes) else chunk
		first, last = chunk.split(CHUNK_SEPARATOR, 1)
		job = frappe.enqueue(
			CHUNK_JOB,
			queue="long",
			timeout=CHUNK_TIMEOUT_SECONDS,
			job_id=f"hierarchy_rebuild.chunk.{first}",
			deduplicate=True,
			first=first,
			last=last,
			run_id=run_id,
		)
		if job is not None:
			return
		_chunk_done(run_id)


def _chunk_done(run_id: str) -> None:
	"""Count one chunk down; the last one queues the relink."""
	pending = _run_key(run_id, "pending")
	remaining = frappe.cache.decr(pending)
	if remaining < 0:  # the run's keys expired: nothing left to track
		frappe.cache.delete(pending)
	elif remaining == 0:
		frappe.cache.delete(pending, _run_key(run_id, "todo"))
		_enqueue_finish(run_id)


def _enqueue_finish(run_id: str) -> None:
	frappe.enqueue(
		FINISH_JOB,
		queue="long",
		timeout=FINISH_TIMEOUT_SECONDS,
		job_id="hierarchy_rebuild.finish",
		deduplicate=True,
		run_id=run_id,
	)
