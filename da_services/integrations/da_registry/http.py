"""HTTP client for the DA Registry staff API (OpenG2P).

Every call carries the signed-in user's own staff IAM access token and CSRF value, taken
from the current request (``_request_credentials``). DA Services holds no registry
identity of its own. Every call is a POST with the OpenG2P envelope and the double-submit
CSRF pair (the same value in the ``X-CSRF-Token`` header and cookie).

DA Services' own permission checks run before any call: the registry checks the token's
role, not which DA the caller may see.

Staff API endpoints used:
    register-data/search_in_a_register     -> find a DA by DA-ID, list DAs by Woreda / Region
    register-data/get_tab_records          -> the DA record (da_details_tab)
    change-requests/create_change_request  -> push_profile_update, push_section_change
    change-requests/get_change_request     -> change_request_status

Host / register / tab / timeout come from Desk **DA Services Settings**; document/import
buckets and section rows from Desk **DA Registry Config** (``from_conf``). Nothing is
read from site_config.json.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import frappe
import requests

from da_services.services import constants as C
from da_services.services.da_registry_config import (
	SEC_DEPENDENT,
	SEC_QUALIFICATION,
	get_config,
	section_register_id,
)
from da_services.services.utils import StaffAPIError, caller_credentials

from .client import (
	DANotFound,
	DARegistryAuthError,
	DARegistryClient,
	DARegistryContractPending,
	DARegistryError,
	DARegistryNotConfigured,
	DARegistryUnavailable,
)
from .mapper import (
	PROFILE_FIELDS,
	profile_changes_to_change_request,
	registry_record_to_da_reference,
)
from .schemas import (
	DA_PLACEHOLDER,
	DAReference,
	IntegrationResult,
	LifecycleOutcome,
	ProfileUpdate,
	SectionChange,
)

PAGE_SIZE = 100

# Lists (My Teams, assignments, Region views) read each DA's record once more; those
# records are kept briefly so a list is not re-read on every page load. A DA's own
# profile and a single DA view are always read live.
RECORD_CACHE_SECONDS = 300
LIST_WORKERS = 8
# A DA-ID always names the same registry record, so the record id found for it is kept.
INTERNAL_ID_CACHE_SECONDS = 24 * 3600
DEFAULT_TIMEOUT_SECONDS = 10

# Registry messages that mean "no such record" rather than a failure
_NOT_FOUND_MARKERS = ("not found", "does not exist", "no record")


def _log_error(title: str, message: str) -> None:
	"""frappe.log_error, skipped on the list worker threads (they have no site context)."""
	if getattr(frappe.local, "site", None):
		frappe.log_error(title=title, message=message)


def _request_credentials(credentials: tuple[str | None, str | None] | None = None) -> tuple[str, str]:
	"""The signed-in user's staff IAM access token and CSRF value, from the current request.

	The frontend sends the token as ``Authorization: Bearer`` and the IAM's CSRF value as
	``X-CSRF-Token`` (or the browser sends it as the cookie of that name). DA Services has
	already validated the token before the endpoint runs. A token DA Services issued
	itself (password sign-in) means nothing to the registry, so it is refused here.
	Missing CSRF is refused — never invent a token (staff rejects it).

	``credentials`` (token, csrf) are used instead of the headers when a caller passes them
	(POST /approvals/action); the same checks apply.
	"""
	request = getattr(frappe.local, "request", None)
	token, csrf = credentials or caller_credentials()
	if not token:
		raise DARegistryAuthError("Sign in through the staff IAM to use the DA Registry")
	issuer = (_jwt_claims(token) or {}).get("iss")
	if issuer and issuer == frappe.conf.get("jwt_issuer"):
		raise DARegistryAuthError(
			"The DA Registry needs the staff IAM (Keycloak) sign-in, not a DA Services password sign-in"
		)
	# Header from caller_credentials; cookie is the double-submit pair the browser may send.
	if not csrf and request is not None:
		csrf = (request.cookies.get("X-CSRF-Token") or "").strip() or None
	if not csrf:
		raise DARegistryAuthError("Missing X-CSRF-Token header or cookie for the DA Registry")
	return token, csrf


class HttpDARegistryClient(DARegistryClient):
	# Full registry ProfileUpdate key set; PCR submit allow-list is narrower.
	editable_profile_fields = frozenset(PROFILE_FIELDS)

	def __init__(
		self,
		base_url: str,
		*,
		register_id: str = "",
		tab_id: str = "",
		intake_form_id: str | None = None,
		import_data_model_id: str | None = None,
		timeout: float = DEFAULT_TIMEOUT_SECONDS,
		master_data_url: str | None = None,
		qualification_register_id: str = "",
		dependent_register_id: str = "",
		document_bucket: str = "",
		import_bucket: str = "",
	):
		self._user_credentials: tuple[str, str] | None = None
		self._attribute_lists: dict[str, dict[str, str]] = {}
		self.base_url = base_url.rstrip("/")
		self.master_data_url = (master_data_url or "").rstrip("/") or None
		self.register_id = register_id
		self.tab_id = tab_id
		self.intake_form_id = intake_form_id or None
		self.import_data_model_id = import_data_model_id or None
		self.timeout = timeout
		# List register ids resolved in from_conf (request thread); list workers have no ORM.
		self.qualification_register_id = qualification_register_id
		self.dependent_register_id = dependent_register_id
		self.document_bucket = document_bucket
		self.import_bucket = import_bucket

	@classmethod
	def from_conf(cls, credentials: tuple[str | None, str | None] | None = None) -> HttpDARegistryClient:
		"""The client for this site, built from Settings host fields + Config buckets/sections.

		DA Services Settings supplies domain, form register id, tab id, timeout, intake/import
		ids and Master Data Domain. DA Registry Config supplies document/import buckets and
		section rows. Auth is always the FE Bearer + CSRF from the request.
		"""
		try:
			cfg = get_config()
		except StaffAPIError as exc:
			raise DARegistryNotConfigured([str(exc)]) from exc
		except frappe.DoesNotExistError as exc:
			# Config Single missing before migrate.
			raise DARegistryNotConfigured([str(exc)]) from exc
		client = cls(
			cfg.base_url,
			register_id=cfg.register_id,
			tab_id=cfg.tab_id,
			intake_form_id=cfg.intake_form_id,
			import_data_model_id=cfg.import_data_model_id,
			timeout=cfg.timeout_seconds or DEFAULT_TIMEOUT_SECONDS,
			master_data_url=cfg.master_data_url,
			qualification_register_id=section_register_id(SEC_QUALIFICATION, cfg),
			dependent_register_id=section_register_id(SEC_DEPENDENT, cfg),
			document_bucket=cfg.document_bucket,
			import_bucket=cfg.import_bucket,
		)
		if credentials:
			client._user_credentials = _request_credentials(credentials)
		return client

	# ------------------------------------------------------------------ reads

	def get_da(self, da_id: str) -> DAReference:
		"""Always read live: a DA's own profile and a single DA view never show a stale copy."""
		internal_id = self._find_internal_id(da_id)
		if not internal_id:
			raise DANotFound(da_id)
		try:
			record = self._da_record(internal_id, da_id)
		except DANotFound:
			# The kept record id no longer answers: search for the DA-ID again next time.
			frappe.cache.delete_value(self._internal_id_key(da_id))
			raise
		self._cache_record(internal_id, record)
		return registry_record_to_da_reference(record)

	def get_da_by_record_id(self, record_id: str) -> DAReference:
		"""Read live by the registry's own record id: one call, no search by DA-ID first."""
		record = self._da_record(record_id)
		self._cache_record(record_id, record)
		return registry_record_to_da_reference(record)

	def list_das(self, *, woreda: str | None = None, region: str | None = None) -> list[DAReference]:
		"""Active DAs of a Woreda (or Region), by Master Data P-code.

		The search answers a few display fields only, so each DA's record is read once
		more for its posting and profile: from the short record cache when it is there,
		otherwise several at a time.
		"""
		if woreda:
			filter_by = {"woreda_code": {"eq": woreda}}
		elif region:
			filter_by = {"region_code": {"eq": region}}
		else:
			filter_by = None
		rows = [
			row
			for row in self._search("", filter_by)
			if str(row.get("functional_record_id") or "").startswith("DA-")
		]
		for row in rows:
			self._cache_internal_id(row["functional_record_id"], row["internal_record_id"])
		records = {row["internal_record_id"]: self._cached_record(row["internal_record_id"]) for row in rows}
		missing = [row for row in rows if records[row["internal_record_id"]] is None]
		if missing:
			self._credentials()  # resolve the token here: the workers have no request context

			def fetch(row):
				try:
					return self._da_record(row["internal_record_id"], row.get("functional_record_id"))
				except DANotFound:
					# Gone between the search and the read: leave it out, keep the rest of the list.
					return None

			with ThreadPoolExecutor(max_workers=min(LIST_WORKERS, len(missing))) as pool:
				for row, record in zip(missing, pool.map(fetch, missing), strict=True):
					records[row["internal_record_id"]] = record
					if record is not None:
						self._cache_record(row["internal_record_id"], record)
		return [
			registry_record_to_da_reference(records[row["internal_record_id"]])
			for row in rows
			if records[row["internal_record_id"]] is not None
		]

	# ------------------------------------------------------------------ caches

	def _record_key(self, internal_id: str) -> str:
		return f"da_registry:record:{self.register_id}:{internal_id}"

	def _cached_record(self, internal_id: str) -> dict | None:
		return frappe.cache.get_value(self._record_key(internal_id))

	def _cache_record(self, internal_id: str, record: dict) -> None:
		frappe.cache.set_value(self._record_key(internal_id), record, expires_in_sec=RECORD_CACHE_SECONDS)

	def _internal_id_key(self, da_id: str) -> str:
		return f"da_registry:internal_id:{self.register_id}:{da_id}"

	def _cache_internal_id(self, da_id: str, internal_id: str) -> None:
		frappe.cache.set_value(
			self._internal_id_key(da_id), internal_id, expires_in_sec=INTERNAL_ID_CACHE_SECONDS
		)

	# ------------------------------------------------------------------ Master Data geography

	def geo_levels(self) -> list[dict]:
		rows = self._master_data_pages(
			"/geo/get_all_geo_levels", {}, action="read Master Data geography levels"
		)
		return [
			{
				"level_id": row["level_id"],
				"mnemonic": str(row.get("level_mnemonic") or "").strip().lower(),
				"parent_level_id": row.get("parent_level_id"),
			}
			for row in rows
			if isinstance(row, dict) and row.get("level_id")
		]

	def geo_level_values(self, level_id: str, parent: str | None = None) -> list[dict]:
		rows = self._master_data_pages(
			"/geo/get_geo_level_values",
			{"level_id": level_id, "parent_level_value_id": parent or ""},
			action=f"read Master Data {level_id} values",
		)
		return [
			{
				"code": row["level_value_id"],
				"name": row.get("level_value_mnemonic") or row["level_value_id"],
				"parent": row.get("parent_level_value_id") or None,
			}
			for row in rows
			if isinstance(row, dict) and row.get("level_value_id")
		]

	def _master_data_base(self) -> str:
		"""Master Data's base URL ("Master Data Domain" of DA Services Settings)."""
		if not self.master_data_url:
			raise DARegistryNotConfigured(["Master Data Domain"])
		return self.master_data_url

	def _master_data_pages(self, path: str, payload: dict, *, action: str) -> list:
		"""Every row of a Master Data list call (the same token as the registry)."""
		return list(self._pages(path, payload, action=action, base=self._master_data_base()))

	def _find_internal_id(self, da_id: str) -> str | None:
		"""The registry's record id of a DA-ID: searched for once, then kept.

		search_text is a partial match on DA-ID, names, Fayda ID, phone and email, and the
		default lists ACTIVE records only: the status is widened and the DA-ID matched
		exactly. The search stops at the first page that holds the DA.
		"""
		internal_id = frappe.cache.get_value(self._internal_id_key(da_id))
		if internal_id:
			return internal_id
		statuses = {"record_status": {"in": ["ACTIVE", "INACTIVE", "ARCHIVED"]}}
		for row in self._search(da_id, statuses):
			if row.get("functional_record_id") == da_id:
				internal_id = row.get("internal_record_id")
				if internal_id:
					self._cache_internal_id(da_id, internal_id)
				return internal_id
		return None

	def _search(self, search_text: str, filter_by: dict | None) -> Iterator[dict]:
		return self._pages(
			"/register-data/search_in_a_register",
			{"register_id": self.register_id},
			action="search DAs",
			search_text=search_text,
			filter_by=filter_by,
		)

	def _pages(
		self,
		path: str,
		payload: dict,
		*,
		action: str,
		base: str | None = None,
		search_text: str = "",
		filter_by: dict | None = None,
	) -> Iterator[dict]:
		"""Every row of a paginated list call, page after page."""
		page = 1
		while True:
			body = self._post(
				path,
				payload,
				pagination={
					"current_page": page,
					"page_size": PAGE_SIZE,
					"search_text": search_text,
					"sort_by": "",
					"filter_by": json.dumps(filter_by) if filter_by else "",
				},
				action=action,
				base=base,
			)
			yield from body.get("response_payload") or []
			pages = (body.get("pagination_response") or {}).get("number_of_pages") or 1
			if page >= pages:
				return
			page += 1

	def _da_record(self, internal_id: str, da_id: str | None = None) -> dict:
		"""The DA's record with its education records and family members, by the registry's
		record id. ``da_id`` is the DA-ID the caller looked the record up by, when there was
		one: it is what a "not found" names."""
		body = self._post(
			"/register-data/get_tab_records",
			{
				"subject_register_id": self.register_id,
				"subject_record_id": internal_id,
				"tab_id": self.tab_id,
			},
			action="read DA record",
			not_found=da_id or internal_id,
		)
		# The tab answers the DA register's section with the DA's own row, and the list
		# sections (DA Registry #66) with rows of their own registers linked to the DA.
		# Register ids are set on the client in from_conf (request thread).
		qual_reg = self.qualification_register_id
		dep_reg = self.dependent_register_id
		record, lists = None, {qual_reg: [], dep_reg: []}
		for section in body.get("response_payload") or []:
			register = section.get("section_register_id")
			rows = section.get("records") or []
			if register == self.register_id:
				if rows and record is None:
					record = dict(rows[0])
			elif register in lists:
				lists[register].extend(
					r for r in rows if r.get("link_internal_record_id") in (None, "", internal_id)
				)
		if record is None:
			raise DANotFound(da_id or internal_id)
		record["_qualifications"] = lists[qual_reg]
		record["_dependents"] = lists[dep_reg]
		return record

	# ------------------------------------------------------------------ commands

	def push_profile_update(self, update: ProfileUpdate) -> IntegrationResult:
		"""Open a registry change request for one section of the DA record.

		DA Services has already approved the change at both of its levels. Once the
		registry's own approval stage is switched off it applies the change a few seconds
		later; until then it waits there. The create answer says PENDING either way, so
		the outcome is read back with change_request_status. The registry allows one
		pending change per DA and section, which also stops a replay from opening a
		second request.
		"""
		try:
			section_id, fields = profile_changes_to_change_request(update.changes)
		except ValueError as exc:
			return IntegrationResult(accepted=False, message=str(exc), retryable=False)

		internal_id = self._find_internal_id(update.da_id)
		if not internal_id:
			return IntegrationResult(accepted=False, message=f"DA {update.da_id} is not in the DA Registry")

		try:
			body = self._post(
				"/change-requests/create_change_request",
				{
					"register_id": self.register_id,
					"tab_id": self.tab_id,
					"section_id": section_id,
					"section_register_id": self.register_id,
					"internal_record_id": internal_id,
					"change_payload": [
						{"internal_record_id": internal_id, "edit_action": "UPDATE", **fields}
					],
				},
				action="create change request",
			)
		except DARegistryUnavailable:
			raise
		except DARegistryError as exc:
			return IntegrationResult(
				accepted=False, message=str(exc), retryable=False, error_code=getattr(exc, "code", None)
			)

		payload = body.get("response_payload") or {}
		if not payload.get("change_request_id"):
			# Without the id the decision can never be read back: better a visible failure.
			return IntegrationResult(
				accepted=False, message="DA Registry gave no change_request_id", retryable=False, raw=payload
			)
		return IntegrationResult(
			accepted=True,
			external_reference=payload["change_request_id"],
			message=f"Registry approval {payload.get('approval_status') or 'PENDING'}",
			raw=payload,
		)

	def push_section_change(self, change: SectionChange) -> IntegrationResult:
		"""Open a change request on a list section (an Education & Professional record and
		its certificates, a family member) or on the photo.

		The registry applies it at once now that its own approval is off; the outcome is
		read back with change_request_status, as for push_profile_update. It allows one
		pending change request per DA and section.
		"""
		internal_id = self._find_internal_id(change.da_id)
		if not internal_id:
			return IntegrationResult(accepted=False, message=f"DA {change.da_id} is not in the DA Registry")
		rows = [
			{k: (internal_id if v == DA_PLACEHOLDER else v) for k, v in row.items()} for row in change.rows
		]
		try:
			body = self._post(
				"/change-requests/create_change_request",
				{
					"register_id": self.register_id,
					"tab_id": self.tab_id,
					"section_id": change.section_id,
					"section_register_id": change.section_register_id or self.register_id,
					"internal_record_id": internal_id,
					"change_payload": rows,
				},
				action="create change request",
			)
		except DARegistryUnavailable:
			raise
		except DARegistryError as exc:
			return IntegrationResult(
				accepted=False, message=str(exc), retryable=False, error_code=getattr(exc, "code", None)
			)
		payload = body.get("response_payload") or {}
		if not payload.get("change_request_id"):
			return IntegrationResult(
				accepted=False, message="DA Registry gave no change_request_id", retryable=False, raw=payload
			)
		return IntegrationResult(
			accepted=True,
			external_reference=payload["change_request_id"],
			message=f"Registry approval {payload.get('approval_status') or 'PENDING'}",
			raw=payload,
		)

	def upload_document(self, filename: str, content: bytes, content_type: str) -> str:
		"""Store a photo or a certificate in the registry's document store; its document_id.

		Only the id this call returns is ever sent in a change request: the registry does
		not check that a document_id it is given exists. ``bucket`` comes from Desk
		**DA Registry Config** ``document_bucket``.
		"""
		if not (self.document_bucket or "").strip():
			raise DARegistryNotConfigured(["DA Registry Config: set Document Bucket"])
		body = self._post(
			"/documents/upload_documents",
			{},
			action="upload a document",
			files={"documents": (filename, content, content_type)},
			form={"bucket": self.document_bucket},
		)
		documents = (body.get("response_payload") or {}).get("documents") or []
		document_id = documents[0].get("document_id") if documents else None
		if not document_id:
			raise DARegistryUnavailable("DA Registry stored the file but returned no document id")
		return str(document_id)

	def push_lifecycle_outcome(self, outcome: LifecycleOutcome) -> IntegrationResult:
		# The registry has no record-status API and no leave / retirement / separation
		# model (ACTIVE / INACTIVE / ARCHIVED only). A transfer is a location change
		# request, which needs the full Master Data geo chain of the new Kebele.
		raise DARegistryContractPending(
			f"The DA Registry has no API for a {outcome.transition_type} outcome yet; "
			"DA Services keeps the lifecycle state."
		)

	def import_agents_file(self, filename: str, content: bytes) -> IntegrationResult:
		"""Upload the file to the registry's document store, then queue it for import.

		Needs the Intake Officer role on the registry (intakeSubmission:edit). The registry
		answers once the file is queued; rows are processed in the background.
		"""
		missing = [
			label
			for label, value in (
				("DA Registry Intake Form ID", self.intake_form_id),
				("DA Registry Import Data Model ID", self.import_data_model_id),
				("DA Registry Config: Import Bucket", self.import_bucket),
			)
			if not value
		]
		if missing:
			raise DARegistryNotConfigured(missing)
		body = self._post(
			"/documents/upload_documents",
			{},
			action="upload the import file",
			files={"documents": (filename, content)},
			form={"bucket": self.import_bucket},
		)
		documents = (body.get("response_payload") or {}).get("documents") or []
		document_id = documents[0].get("document_id") if documents else None
		if not document_id:
			raise DARegistryUnavailable("DA Registry stored the import file but returned no document id")

		body = self._post(
			"/input-mechanism-data/enqueue_import_file",
			{
				"document_id": document_id,
				"data_model_id": self.import_data_model_id,
				"register_id": self.register_id,
				"intake_form_id": self.intake_form_id,
			},
			action="queue the import file",
		)
		payload = body.get("response_payload") or {}
		return IntegrationResult(
			accepted=True,
			external_reference=payload.get("import_file_id"),
			message="Queued for import",
			raw={"document_id": document_id, **payload},
		)

	def list_import_exceptions(self, *, page: int = 1, page_size: int = 50) -> dict:
		"""Needs the Integration Manager role on the registry (incomingMessage:view)."""
		body = self._post(
			"/da/search_exceptions",
			{"source": "file_import", "exception_type": None, "state": None},
			action="list import exceptions",
			pagination={"current_page": page, "page_size": page_size},
		)
		return {
			"items": body.get("response_payload") or [],
			"total": (body.get("pagination_response") or {}).get("number_of_items") or 0,
		}

	def attribute_values(self, attribute_id: str) -> dict[str, str]:
		"""One Master Data code list, {value_id: label}: a single call for this list, however
		often this client is asked for it."""
		if attribute_id in self._attribute_lists:
			return self._attribute_lists[attribute_id]
		body = self._post(
			"/attributes/get_attribute_values",
			{"attribute_id": attribute_id},
			action=f"read Master Data {attribute_id}",
			pagination={
				"current_page": 1,
				"page_size": 500,
				"search_text": "",
				"sort_by": "",
				"filter_by": "",
			},
			base=self._master_data_base(),
		)
		values = (body.get("response_payload") or {}).get("attribute_values") or []
		self._attribute_lists[attribute_id] = {
			v["value_id"]: v.get("value_display") or v["value_id"] for v in values
		}
		return self._attribute_lists[attribute_id]

	def document_links(self, document_ids: list[str]) -> dict[str, str]:
		"""Short-lived links to registry documents, {document_id: url}.

		The staff portal opens a saved file the same way: ``get_documents`` with the ids,
		each answer row carrying a ``presigned_url`` (DA Registry #66, FileListCellWidget).
		Not yet exercised against a live registry.
		"""
		ids = [d for d in dict.fromkeys(document_ids) if d]
		if not ids:
			return {}
		body = self._post("/documents/get_documents", {"document_ids": ids}, action="read document links")
		payload = body.get("response_payload")
		rows = payload if isinstance(payload, list) else (payload or {}).get("documents") or []
		links = {}
		for i, row in enumerate(rows):
			if not isinstance(row, dict):
				continue
			url = row.get("presigned_url") or row.get("url")
			doc = row.get("document_id") or (ids[i] if i < len(ids) else None)
			if doc and url:
				links[str(doc)] = url
		return links

	def change_request_status(self, reference: str) -> str:
		body = self._post(
			"/change-requests/get_change_request",
			{"change_request_id": reference},
			action="read change request",
			not_found=reference,
		)
		status = str((body.get("response_payload") or {}).get("approval_status") or "PENDING").upper()
		return {"APPROVED": "Approved", "REJECTED": "Rejected"}.get(status, "Pending")

	# ------------------------------------------------------------------ transport

	def _post(
		self,
		path: str,
		payload: dict,
		*,
		action: str,
		pagination: dict | None = None,
		not_found: str | None = None,
		files: dict | None = None,
		form: dict | None = None,
		base: str | None = None,
	) -> dict:
		"""POST one staff API call; return response_body.

		With ``files`` the call is multipart (``form`` fields plus the files) instead of
		the JSON envelope, as the document upload expects. ``base`` sends the call to
		another host on the same token, such as Master Data.
		"""
		envelope = {
			"request_header": {
				"request_id": str(uuid.uuid4()),
				"request_timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
				"sender_app_mnemonic": C.SENDER_APP,
				"sender_app_url": f"https://{C.SENDER_APP}",
			},
			"request_body": {"request_payload": payload},
		}
		if pagination is not None:
			envelope["request_body"]["pagination_request"] = pagination

		url = (base or self.base_url) + path
		token, csrf = self._credentials()
		# Double submit: a server-to-server call has no browser cookie, so the CSRF value
		# goes in the header and, with the same value, in the cookie.
		headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": csrf}
		body = {"files": files, "data": form} if files else {"json": envelope}
		if not files:
			headers["Content-Type"] = "application/json"
		try:
			response = requests.post(
				url,
				headers=headers,
				cookies={"X-CSRF-Token": csrf},
				timeout=self.timeout,
				**body,
			)
		except requests.RequestException as exc:
			_log_error(title="DA Registry unreachable", message=f"{action}: {url}: {exc!s}")
			raise DARegistryUnavailable(f"DA Registry unreachable ({action})") from exc

		if response.status_code in (401, 403):
			# The user's own token: expired (sign in again) or without the registry role.
			try:
				message = (response.json().get("response_header") or {}).get("response_error_message") or ""
			except ValueError:
				message = ""
			raise DARegistryAuthError(
				f"DA Registry refused the signed-in user's token ({action}): {message or response.status_code}",
				http_status_code=response.status_code,
			)

		if response.status_code >= 500:
			_log_error(title="DA Registry error", message=f"{action}: HTTP {response.status_code} {url}")
			raise DARegistryUnavailable(f"DA Registry failed to {action} (HTTP {response.status_code})")
		try:
			data = response.json()
		except ValueError:
			data = None
		if response.status_code >= 400:
			# 413 or an HTML 404 from the gateway: retrying the same call will not help.
			header = (data or {}).get("response_header") or {}
			message = header.get("response_error_message") or getattr(response, "reason", "") or ""
			_log_error(
				title="DA Registry rejected request",
				message=f"{action}: HTTP {response.status_code} {url}\n{message[:300]}",
			)
			raise DARegistryError(f"DA Registry refused to {action} (HTTP {response.status_code}): {message}")
		if data is None:
			raise DARegistryUnavailable(f"DA Registry answered {action} with non-JSON")

		header = data.get("response_header") or {}
		message = header.get("response_error_message") or ""
		if header.get("response_status") != "SUCCESS":
			if not_found and any(m in message.lower() for m in _NOT_FOUND_MARKERS):
				raise DANotFound(not_found)
			code = str(header.get("response_error_code") or "").strip() or None
			# A refusal is HTTP 200: log it here, or nothing records why a call failed.
			_log_error(
				title="DA Registry refused request",
				message=f"{action}: {code or 'no code'} {path}\n{message[:300]}",
			)
			raise DARegistryError(
				f"DA Registry refused to {action}: {message or 'no reason given'}", code=code
			)
		return data.get("response_body") or {}

	# ------------------------------------------------------------------ auth

	def _credentials(self) -> tuple[str, str]:
		"""(bearer token, CSRF value) of the signed-in user, read once per client."""
		if self._user_credentials is None:
			self._user_credentials = _request_credentials()
		return self._user_credentials


def _jwt_claims(token: str) -> dict | None:
	"""The claims of a JWT, without verifying it (the registry verifies)."""
	try:
		payload = token.split(".")[1]
		claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
	except IndexError, ValueError, TypeError:
		return None
	return claims if isinstance(claims, dict) else None
