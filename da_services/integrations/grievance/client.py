"""OAN Grievance Service client boundary.

DA Services never owns grievance data. It talks to the Grievance Service through
``HttpGrievanceClient`` only: live calls that forward the caller's ``Authorization``
bearer. Public gateway URLs are ``/v1/...`` (no ``/api``); APISIX rewrites to Frappe.

The base URL is ``grievance_base_url`` on DA Services Settings. See
``docs/grievance-da-http.md``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import frappe
import requests
from frappe.utils import cint

from da_services.services.utils import (
	SETTINGS_DOCTYPE,
	StaffAPIError,
	base_url_from_domain,
	caller_credentials,
)

from .mapper import (
	error_text,
	ticket_from_duplicate,
	to_grievance_result,
	to_upstream_submission,
)
from .schemas import (
	EvidenceFile,
	GrievanceAction,
	GrievanceResult,
	GrievanceSubmission,
)


class GrievanceServiceError(Exception):
	pass


class GrievanceNotFound(GrievanceServiceError):
	pass


class GrievanceServiceUnavailable(GrievanceServiceError):
	"""Transient: timeout, connection error, 5xx. Callers may retry."""

	http_status_code = 503


class GrievanceRejected(GrievanceServiceError):
	"""Upstream refused the call (4xx). Not queued."""


class GrievanceAlreadyFiled(GrievanceServiceError):
	"""Same client_submission_uuid. ``ticket_number`` is the original case."""

	def __init__(self, ticket_number: str):
		super().__init__(ticket_number)
		self.ticket_number = ticket_number


class GrievanceClient(ABC):
	"""Upstream payloads are returned as they arrive (the ``data`` of the envelope).

	The DA routes pass them on untouched; nothing here renames or drops fields.
	"""

	@abstractmethod
	def submit_grievance(self, submission: GrievanceSubmission) -> dict:
		"""Create a grievance. Returns the upstream response data."""

	@abstractmethod
	def list_grievances(
		self,
		*,
		region: str | list[str] | None = None,
		woreda: str | list[str] | None = None,
		complainant_id: str | list[str] | None = None,
		status: str | None = None,
		page: int = 1,
		page_size: int = 20,
		service_category: str | None = None,
		grievance_type: str | None = None,
		search: str | None = None,
		administrative_area: str | None = None,
		from_date: str | None = None,
		to_date: str | None = None,
		farmer_id: str | None = None,
		**filters,
	) -> dict:
		"""Scoped grievance list: the upstream ``{items, pagination}`` data.

		``filters`` carries the rest of the upstream list query: category, type,
		department, zone, kebele, channel, escalated, submitter, sort, and limit.
		"""

	@abstractmethod
	def get_grievance(self, ticket_id: str) -> dict:
		"""Fetch full grievance detail (the timeline envelope). Raises GrievanceNotFound."""

	@abstractmethod
	def take_action(self, action: GrievanceAction) -> GrievanceResult:
		"""Resolve, escalate, reassign, or add a note."""

	@abstractmethod
	def get_timeline(self, ticket_id: str) -> dict:
		"""Fetch the timeline envelope for a ticket."""

	@abstractmethod
	def get_options(self, **params) -> dict:
		"""Fetch category and status options for form dropdowns."""

	@abstractmethod
	def get_summary(self) -> dict:
		"""KPI cards from the grievance service. The payload is not remapped."""

	@abstractmethod
	def upload_attachments(
		self, ticket_id: str, files: list[EvidenceFile], *, document_type: str | None = None
	) -> list[dict]:
		"""Attach evidence to a filed grievance. Returns the upstream rows as sent.

		The service owns the rules (file type, 10 MB a file, 10 files a case) and applies
		them to the whole call: one refused file refuses them all. Raises GrievanceNotFound
		for an unknown ticket and GrievanceRejected for a refusal.
		"""

	@abstractmethod
	def list_attachments(self, ticket_id: str) -> list[dict]:
		"""Evidence on a grievance, oldest first, each with its scan status."""

	@abstractmethod
	def list_farmer_documents(
		self,
		farmer_id: str,
		*,
		page: int = 1,
		page_size: int = 20,
		document_type: str | None = None,
		scan_status: str | None = None,
		from_date: str | None = None,
		to_date: str | None = None,
	) -> dict:
		"""Every document on any grievance filed with this farmer_id: upstream ``{items, pagination}``."""

	@abstractmethod
	def get_attachment_content(self, attachment_id: str) -> bytes:
		"""The bytes of one attachment. The service refuses until its virus scan is Clean."""


# Defaults only: get_client() passes the DA Services Settings values. An upload or a
# download moves up to 10 MB a file, so it gets longer than a JSON call.
_DEFAULT_TIMEOUT_SECONDS = 20
_DEFAULT_TRANSFER_TIMEOUT_SECONDS = 120
_FALLBACK_MIME_TYPE = "application/octet-stream"


def _file_parts(files: list[EvidenceFile]) -> list:
	"""Multipart parts for an upload: every file under ``files``."""
	return [("files", (f.file_name, f.content, f.mime_type or _FALLBACK_MIME_TYPE)) for f in files]


def _query_param(value) -> str | None:
	"""One query value. Lists are comma-separated, which the upstream parser accepts."""
	if isinstance(value, bool):
		return "1" if value else "0"
	if value is None:
		return None
	if isinstance(value, (list, tuple)):
		parts = [str(item).strip() for item in value if str(item).strip()]
		return ",".join(parts) or None
	text = str(value).strip()
	return text or None


class HttpGrievanceClient(GrievanceClient):
	"""Live client. Paths and the walk-in body follow the grievance collection."""

	def __init__(
		self,
		base_url: str,
		timeout: int = _DEFAULT_TIMEOUT_SECONDS,
		transfer_timeout: int = _DEFAULT_TRANSFER_TIMEOUT_SECONDS,
		access_token: str | None = None,
	):
		self.base_url = base_url.rstrip("/")
		self.timeout = timeout
		# A transfer never gets less time than a plain call.
		self.transfer_timeout = max(timeout, transfer_timeout)
		self._access_token = access_token

	def _request(self, method: str, path: str, *, params=None, json_body=None, auth: bool = True):
		return self._handle_response(self._send(method, path, params=params, json_body=json_body, auth=auth))

	def _send(
		self,
		method: str,
		path: str,
		*,
		params=None,
		json_body=None,
		files=None,
		form=None,
		auth: bool = True,
		timeout: int | None = None,
	) -> requests.Response:
		"""One call to the Grievance Service; the raw response, unchecked.

		``files`` and ``form`` make it multipart/form-data. requests writes that
		Content-Type itself, boundary included, so it is not set here.
		"""
		headers = {"Accept": "application/json"}
		if json_body is not None:
			headers["Content-Type"] = "application/json"
		if auth:
			# Background sync passes access_token; request path uses shared caller_credentials.
			if self._access_token:
				headers["Authorization"] = f"Bearer {self._access_token}"
			else:
				token = caller_credentials()[0]
				if token:
					headers["Authorization"] = f"Bearer {token}"

		try:
			return requests.request(
				method,
				f"{self.base_url}{path}",
				params=params,
				json=json_body,
				files=files,
				data=form,
				headers=headers,
				timeout=timeout or self.timeout,
			)
		except (requests.ConnectionError, requests.Timeout) as exc:
			raise GrievanceServiceUnavailable(str(exc)) from exc

	def _handle_response(self, response: requests.Response):
		text = response.text or ""
		try:
			body = response.json()
		except ValueError:
			body = {}
		if response.status_code == 404:
			raise GrievanceNotFound(error_text(body, text) or "Not found")
		if response.status_code >= 500:
			raise GrievanceServiceUnavailable(f"HTTP {response.status_code}")
		duplicate = ticket_from_duplicate(error_text(body, text))
		if duplicate and (
			response.status_code >= 400 or (isinstance(body, dict) and body.get("status") == "error")
		):
			raise GrievanceAlreadyFiled(duplicate)
		if response.status_code >= 400 or (isinstance(body, dict) and body.get("status") == "error"):
			raise GrievanceRejected(error_text(body, text) or f"HTTP {response.status_code}")
		if isinstance(body, dict) and "data" in body:
			data = body["data"]
		else:
			data = body
		return data if data is not None else {}

	def submit_grievance(self, submission: GrievanceSubmission) -> dict:
		"""POST /v1/grievances. JSON when there are no files; multipart when there are."""
		body = to_upstream_submission(submission)
		kwargs = (
			{
				"form": body,
				"files": _file_parts(submission.files),
				"timeout": self.transfer_timeout,
			}
			if submission.files
			else {"json_body": body}
		)
		try:
			data = self._handle_response(self._send("POST", "/v1/grievances", **kwargs))
		except GrievanceAlreadyFiled as exc:
			# Upstream answers a replay with an error body, not a success payload;
			# the original ticket number is all that can be passed on. Evidence
			# already filed with it is listed with its real upstream rows.
			result = {"ticket_number": exc.ticket_number}
			if submission.files:
				result["attachments"] = self.list_attachments(exc.ticket_number)
			return result
		return data if isinstance(data, dict) else {}

	def list_grievances(
		self,
		*,
		region: str | list[str] | None = None,
		woreda: str | list[str] | None = None,
		complainant_id: str | list[str] | None = None,
		status: str | None = None,
		page: int = 1,
		page_size: int = 20,
		service_category: str | None = None,
		grievance_type: str | None = None,
		search: str | None = None,
		administrative_area: str | None = None,
		from_date: str | None = None,
		to_date: str | None = None,
		farmer_id: str | None = None,
		**filters,
	) -> dict:
		# complainant_id is a DA Registry id. The FE bearer scopes the upstream list.
		del complainant_id
		params: dict = {"page": page, "page_size": page_size}
		named = {
			"region": region,
			"woreda": woreda,
			"status": status,
			"service_category": service_category,
			"grievance_type": grievance_type,
			"search": search,
			"administrative_area": administrative_area,
			"from_date": from_date,
			"to_date": to_date,
			"farmer_id": farmer_id,
			**filters,
		}
		params["sort_order"] = _query_param(named.pop("sort_order", None)) or "desc"
		for key, value in named.items():
			encoded = _query_param(value)
			if encoded is not None:
				params[key] = encoded
		data = self._request("GET", "/v1/grievances", params=params)
		return data if isinstance(data, dict) else {}

	def get_grievance(self, ticket_id: str) -> dict:
		"""The case is the timeline envelope. There is no ticket GET."""
		data = self._request("GET", f"/v1/grievances/{ticket_id}/timeline")
		if not isinstance(data, dict):
			raise GrievanceNotFound(ticket_id)
		return data

	def take_action(self, action: GrievanceAction) -> GrievanceResult:
		"""Officer action. Not exposed on the DA routes. Body matches collection K11/K13."""
		data = self._request(
			"POST",
			f"/v1/grievances/{action.ticket_id}/action",
			json_body={
				"action": action.action_type,
				"reason": action.comment or action.resolution or "",
			},
		)
		if not isinstance(data, dict):
			data = {}
		return to_grievance_result({"accepted": True, "ticket_id": action.ticket_id, **data})

	def get_timeline(self, ticket_id: str) -> dict:
		data = self._request("GET", f"/v1/grievances/{ticket_id}/timeline")
		return data if isinstance(data, dict) else {}

	def get_options(self, **params) -> dict:
		"""Intake lists are public. Queue statuses come from the authenticated options route."""
		service_category = _query_param(params.get("service_category") or params.get("category"))
		intake_params: dict[str, str] = {}
		if service_category:
			intake_params["service_category"] = service_category
		for name in ("search_country", "country", "include_phone_extensions"):
			encoded = _query_param(params.get(name))
			if encoded is not None:
				intake_params[name] = encoded
		intake = self._request("GET", "/v1/submitters/options", params=intake_params or None, auth=False)
		if not isinstance(intake, dict):
			intake = {}
		staff_params: dict[str, str] = {}
		for name in ("service_category", "category", "department", "administrative_area"):
			encoded = _query_param(params.get(name))
			if encoded is not None:
				staff_params[name] = encoded
		staff = self._request("GET", "/v1/grievances/options", params=staff_params or None)
		# Two upstream payloads, merged as sent: no field is renamed or rebuilt.
		if isinstance(staff, dict):
			if staff.get("statuses"):
				intake["statuses"] = staff["statuses"]
			for key in ("departments", "submission_channels", "officers"):
				if key in staff:
					intake[key] = staff[key]
		return intake

	def get_summary(self) -> dict:
		"""GET /v1/grievances/summary. A 200 body with an error is refused, not forwarded."""
		data = self._request("GET", "/v1/grievances/summary")
		if isinstance(data, dict) and (data.get("exception") or data.get("exc") or data.get("exc_type")):
			raise GrievanceRejected(error_text(data) or "Grievance summary failed")
		if not isinstance(data, dict):
			raise GrievanceServiceError("Grievance summary response was not an object")
		return data

	def upload_attachments(
		self, ticket_id: str, files: list[EvidenceFile], *, document_type: str | None = None
	) -> list[dict]:
		"""POST /v1/grievances/{ticket}/attachments, multipart, every file under ``files``."""
		response = self._send(
			"POST",
			f"/v1/grievances/{ticket_id}/attachments",
			files=_file_parts(files),
			form={"document_type": document_type} if document_type else None,
			timeout=self.transfer_timeout,
		)
		data = self._handle_response(response)
		return data if isinstance(data, list) else []

	def list_attachments(self, ticket_id: str) -> list[dict]:
		data = self._request("GET", f"/v1/grievances/{ticket_id}/attachments")
		return data if isinstance(data, list) else []

	def list_farmer_documents(
		self,
		farmer_id: str,
		*,
		page: int = 1,
		page_size: int = 20,
		document_type: str | None = None,
		scan_status: str | None = None,
		from_date: str | None = None,
		to_date: str | None = None,
	) -> dict:
		"""GET /v1/farmers/{farmer_id}/documents. Only the documented filters are sent."""
		params: dict = {"page": page, "page_size": page_size}
		for key, value in {
			"document_type": document_type,
			"scan_status": scan_status,
			"from_date": from_date,
			"to_date": to_date,
		}.items():
			encoded = _query_param(value)
			if encoded is not None:
				params[key] = encoded
		data = self._request("GET", f"/v1/farmers/{farmer_id}/documents", params=params)
		return data if isinstance(data, dict) else {}

	def get_admin_level_chart(self, *, level: str = "kebele", region: str | None = None) -> list[dict]:
		"""``GET /v1/charts/grvByAdminLevel`` — aggregate counts by admin level."""
		params: dict = {"level": level}
		if region:
			params["region"] = region
		data = self._request("GET", "/v1/charts/grvByAdminLevel", params=params)
		return data if isinstance(data, list) else []

	def get_attachment_content(self, attachment_id: str) -> bytes:
		"""GET /v1/attachments/{id}/view. Success is the file itself, a failure the JSON envelope."""
		response = self._send(
			"GET",
			f"/v1/attachments/{attachment_id}/view",
			timeout=self.transfer_timeout,
		)
		if response.status_code >= 400:
			self._handle_response(response)  # raises: not found, refused, or unavailable
		return response.content


def client_with_token(access_token: str) -> HttpGrievanceClient:
	"""HTTP client using an explicit Bearer token (background sync). FE callers use ``get_client``."""
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	try:
		base_url = base_url_from_domain(settings.get("grievance_base_url"), "Grievance Base URL")
	except StaffAPIError as exc:
		raise GrievanceServiceError(str(exc)) from exc
	return HttpGrievanceClient(
		base_url,
		timeout=cint(settings.get("grievance_timeout_seconds")) or _DEFAULT_TIMEOUT_SECONDS,
		access_token=access_token,
	)


def get_client() -> GrievanceClient:
	"""HTTP client from DA Services Settings: base URL and both timeouts, read once."""
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	try:
		base_url = base_url_from_domain(settings.get("grievance_base_url"), "Grievance Base URL")
	except StaffAPIError as exc:
		raise GrievanceServiceError(str(exc)) from exc
	return HttpGrievanceClient(
		base_url,
		timeout=cint(settings.get("grievance_timeout_seconds")) or _DEFAULT_TIMEOUT_SECONDS,
		transfer_timeout=cint(settings.get("grievance_transfer_timeout_seconds"))
		or _DEFAULT_TRANSFER_TIMEOUT_SECONDS,
	)
