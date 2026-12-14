"""A2C loan-applications pass-through via DA Services Settings ``a2c_api_domain``.

One outbound GET per call; upstream JSON is returned unchanged.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import frappe
import requests

from da_services.services.utils import (
	SETTINGS_DOCTYPE,
	StaffAPIError,
	base_url_from_domain,
	caller_credentials,
)

DEFAULT_TIMEOUT = 20
LOAN_APPLICATIONS_PATH = "/v1/loan-applications"
LEADS_PATH = "/v1/leads"

cached_client: HttpA2CClient | None = None


class A2CError(Exception):
	def __init__(self, message: str, *, status_code: int | None = None):
		super().__init__(message)
		self.status_code = status_code


class HttpA2CClient:
	def __init__(self, base_url: str, *, timeout: int = DEFAULT_TIMEOUT):
		self.base_url = base_url.rstrip("/")
		self.timeout = timeout

	def list_loan_applications(
		self,
		farmer_id: str,
		*,
		page: int = 1,
		page_size: int = 20,
	) -> dict[str, Any]:
		return self.get(
			LOAN_APPLICATIONS_PATH,
			params={"farmer_id": farmer_id, "page": page, "page_size": page_size},
		)

	def get_loan_application_full_profile(self, application_id: str) -> dict[str, Any]:
		path = f"{LOAN_APPLICATIONS_PATH}/{quote(application_id, safe='')}/full-profile"
		return self.get(path)

	def get_lead_credit_info(self, lead_id: str) -> dict[str, Any]:
		path = f"{LEADS_PATH}/{quote(lead_id, safe='')}/credit-info"
		return self.get(path)

	def get(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
		token = caller_credentials()[0]
		if not token:
			raise A2CError("Missing Authorization header", status_code=401)
		auth = f"Bearer {token}"

		try:
			response = requests.get(
				f"{self.base_url}{path}",
				params=params,
				headers={"Accept": "application/json", "Authorization": auth},
				timeout=self.timeout,
			)
		except (requests.ConnectionError, requests.Timeout) as exc:
			raise A2CError(str(exc), status_code=503) from exc

		# Status first so HTML/non-JSON gateway errors keep 401/403/404 (not 502).
		if response.status_code >= 400:
			raise A2CError(f"A2C HTTP {response.status_code}", status_code=response.status_code)

		try:
			body = response.json()
		except ValueError as exc:
			raise A2CError(
				f"Invalid JSON from A2C (HTTP {response.status_code})",
				status_code=502,
			) from exc

		return body if isinstance(body, dict) else {"data": body}


def get_a2c_client() -> HttpA2CClient:
	global cached_client
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	try:
		base_url = base_url_from_domain(settings.get("a2c_api_domain"), "A2C API Domain")
	except StaffAPIError as exc:
		# Missing Settings is a site config gap (ops), not bad caller input.
		raise A2CError(str(exc), status_code=503) from exc

	# Rebuild when Settings domain changes (cache is per process).
	if cached_client is not None and cached_client.base_url == base_url:
		return cached_client

	cached_client = HttpA2CClient(base_url)
	return cached_client


def reset_client():
	"""Clear the Settings-built client cache (needed when tests change ``a2c_api_domain``)."""
	global cached_client
	cached_client = None
