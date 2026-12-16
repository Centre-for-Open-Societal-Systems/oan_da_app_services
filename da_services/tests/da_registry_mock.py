"""In-memory DA Registry for the tests: what ``get_client()`` answers with while the suite
runs (``setup.install.before_tests``). The app itself has no such client: a site always
calls the registry named in DA Services Settings.

Coded fields hold Master Data codes, as the real client answers them. Fixture DAs cover
the states Part 2 has to handle: an active published DA, one on
leave, one separated, and one still awaiting Woreda review (not yet Active, so no
lifecycle action should be allowed on it).
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime

from da_services.integrations.da_registry.client import DANotFound, DARegistryClient
from da_services.integrations.da_registry.mapper import (
	dependent_register_id,
	dependent_rows,
	qualification_register_id,
	qualification_rows,
)
from da_services.integrations.da_registry.schemas import (
	DAReference,
	IntegrationResult,
	LifecycleOutcome,
	ProfileUpdate,
	SectionChange,
)
from da_services.services import constants as C
from da_services.setup.seed_demo import FIXTURE_GEO

FIXTURE_DAS: dict[str, dict] = {
	"DA-000001": {
		"da_id": "DA-000001",
		"full_name": "Abebe Kebede",
		"active_status": C.ACTIVE_STATUS_ACTIVE,
		"approval_status": "Published",
		"region": "ET04",
		"zone": "ET04-Z01",
		"woreda": "ET04-W01",
		"assigned_kebele": "ET04-W01-K03",
		"education_tier": "DIPLOMA",
		"fayda_status": "Verified",
		"phone": "+251911000001",
		"specialisation": "CROP_PRODUCTION",
		"position": "DEVELOPMENT_AGENT",
		"position_code": "DEVELOPMENT_AGENT",
		"passout_year": 2011,
		"joined_at": "2019-09-01",
		"farmer_count": 128,
		"version": 3,
		# DA Registry #66: the photo's document, Education & Professional records with
		# certificates (main record first), family members.
		"photo_document_id": "doc-photo-000001",
		"qualifications": [
			{
				"id": "qual-000001-2",
				"education_level": "DIPLOMA",
				"passout_year": 2011,
				"certificates": [{"document_id": "doc-cert-000001-a", "name": "diploma.pdf"}],
				"is_main": True,
			},
			{
				"id": "qual-000001-1",
				"education_level": "CERTIFICATE",
				"passout_year": 2008,
				"certificates": [],
				"is_main": False,
			},
		],
		"dependents": [
			{
				"id": "dep-000001-1",
				"name": "Almaz Abebe",
				"relationship": "REL_DAUGHTER",
				"date_of_birth": "2015-03-02",
			}
		],
	},
	"DA-000002": {
		"da_id": "DA-000002",
		"full_name": "Marta Tesfaye",
		"active_status": C.ACTIVE_STATUS_ON_LEAVE,
		"approval_status": "Published",
		"region": "ET04",
		"zone": "ET04-Z01",
		"woreda": "ET04-W01",
		"assigned_kebele": "ET04-W01-K07",
		"education_tier": "DEGREE",
		"fayda_status": "Verified",
		"phone": "+251911000002",
		"specialisation": "LIVESTOCK",
		"position": "SENIOR_DA",
		"position_code": "SENIOR_DA",
		"joined_at": "2017-03-15",
		"farmer_count": 96,
		"version": 5,
	},
	"DA-000003": {
		"da_id": "DA-000003",
		"full_name": "Yonas Alemu",
		"active_status": C.ACTIVE_STATUS_SEPARATED,
		"approval_status": "Published",
		"region": "ET03",
		"zone": "ET03-Z02",
		"woreda": "ET03-W02",
		"assigned_kebele": None,
		"education_tier": "DIPLOMA",
		"fayda_status": "Verified",
		"phone": "+251911000003",
		"specialisation": "NATURAL_RESOURCES",
		"joined_at": "2012-01-10",
		"farmer_count": 0,
		"version": 9,
	},
	"DA-000004": {
		"da_id": "DA-000004",
		"full_name": "Hana Girma",
		"active_status": C.ACTIVE_STATUS_ACTIVE,
		"approval_status": "Awaiting review",
		"region": "ET03",
		"zone": "ET03-Z02",
		"woreda": "ET03-W02",
		"assigned_kebele": "ET03-W02-K01",
		"education_tier": "DEGREE",
		"fayda_status": "Pending",
		"phone": "+251911000004",
		"specialisation": "CROP_PRODUCTION",
		"joined_at": "2026-07-01",
		"farmer_count": 0,
		"version": 1,
	},
}


GEO_LEVELS = ("region", "zone", "woreda", "kebele")


# Master Data code lists, {attribute_id: {value_id: label}}: what a change request is checked against
FIXTURE_ATTRIBUTES: dict[str, dict[str, str]] = {
	"DA_EDUCATION_LEVEL": {
		"CERTIFICATE": "Certificate",
		"DIPLOMA": "Diploma",
		"DEGREE": "Degree",
		"MASTERS": "Masters",
	},
	"DA_SPECIALISATION": {
		"CROP_PRODUCTION": "Crop production",
		"LIVESTOCK": "Livestock",
		"NATURAL_RESOURCES": "Natural resources",
	},
	"DA_POSITION": {
		"DEVELOPMENT_AGENT": "Development agent",
		"SENIOR_DA": "Senior DA",
		"SUPERVISOR": "Supervisor",
		"COMMUNICATION_OFFICER": "Communication officer",
		"EXECUTIVE_OFFICER": "Executive officer",
		"ADMIN": "Admin",
	},
	"DA_RELATIONSHIP": {
		"REL_SPOUSE": "Spouse",
		"REL_SON": "Son",
		"REL_DAUGHTER": "Daughter",
		"REL_OTHER": "Other",
	},
	"PREFIX": {"ATO": "Ato", "WROS": "W/ro", "DR": "Dr"},
	"GENDER": {"MALE": "Male", "FEMALE": "Female"},
	"MARITAL_STATUS": {
		"SINGLE": "Single",
		"MARRIED": "Married",
		"DIVORCED": "Divorced",
		"WIDOWED": "Widowed",
	},
}
COUNTRY = ("ET", "Ethiopia")

# ProfileUpdate.changes key -> fixture key
_PROFILE_KEYS = {
	"phone": "phone",
	"telegram_number": "telegram_number",
	"alternate_number": "alternate_number",
	"email": "email",
	"home_address": "home_address",
	"specialisation": "specialisation",
	"position": "position",
	"joined_date": "joined_at",
	"reports_to": "reports_to",
	"prefix": "salutation",
	"first_name": "first_name",
	"father_name": "father_name",
	"grandfather_name": "grandfather_name",
	"fayda_id": "fayda_id",
	"gender": "gender",
	"marital_status": "marital_status",
	"birth_month_ec": "birth_month_ec",
	"birth_year_ec": "birth_year_ec",
	"language": "language",
	"photo_url": "photo_url",
}


def _int(value) -> int | None:
	return int(value) if value not in (None, "") else None


def mock_record_id(da_id: str) -> str:
	"""The record id the mock registry gives a fixture DA that names none."""
	return f"rec-{da_id}"


def to_da_reference(payload: dict) -> DAReference:
	"""A fixture DA (FSD Part 1 data model names) as the DAReference a client answers with."""
	return DAReference(
		da_id=str(payload["da_id"]),
		full_name=payload.get("full_name") or "",
		active_status=payload.get("active_status") or "",
		approval_status=payload.get("approval_status") or "",
		region=payload.get("region"),
		zone=payload.get("zone"),
		woreda=payload.get("woreda"),
		kebele=payload.get("assigned_kebele") or payload.get("kebele"),
		education_tier=payload.get("education_tier"),
		fayda_status=payload.get("fayda_status"),
		phone=payload.get("phone"),
		specialisation=payload.get("specialisation"),
		joined_at=payload.get("joined_at") or payload.get("joined_on"),
		farmer_count=int(payload["farmer_count"]) if payload.get("farmer_count") is not None else None,
		email=payload.get("email"),
		telegram_number=payload.get("telegram_number"),
		alternate_number=payload.get("alternate_number"),
		home_address=payload.get("home_address"),
		language=payload.get("language"),
		photo_url=payload.get("photo_url"),
		photo_document_id=payload.get("photo_document_id"),
		qualifications=[dict(q) for q in payload.get("qualifications") or []],
		dependents=[dict(d) for d in payload.get("dependents") or []],
		salutation=payload.get("salutation"),
		first_name=payload.get("first_name"),
		father_name=payload.get("father_name"),
		grandfather_name=payload.get("grandfather_name"),
		fayda_id=payload.get("fayda_id"),
		gender=payload.get("gender"),
		marital_status=payload.get("marital_status"),
		birth_month_ec=_int(payload.get("birth_month_ec")),
		birth_year_ec=_int(payload.get("birth_year_ec")),
		position=payload.get("position"),
		position_code=payload.get("position_code"),
		reports_to=payload.get("reports_to"),
		passout_year=_int(payload.get("passout_year")),
		record_id=payload.get("record_id") or mock_record_id(str(payload["da_id"])),
		record_status=payload.get("record_status")
		or ("ACTIVE" if payload.get("active_status") == C.ACTIVE_STATUS_ACTIVE else "INACTIVE"),
		last_approved_at=payload.get("last_approved_at"),
		last_approved_by=payload.get("last_approved_by"),
		source=payload.get("source"),
		source_version=str(payload["version"]) if payload.get("version") is not None else None,
		fetched_at=datetime.now(UTC),
	)


class MockDARegistryClient(DARegistryClient):
	_instance: MockDARegistryClient | None = None

	def __init__(self, records: dict[str, dict] | None = None):
		# Copy so tests that mutate never leak into each other.
		self._records = copy.deepcopy(records or FIXTURE_DAS)
		self._outcomes: dict[str, IntegrationResult] = {}
		self.imports: list[tuple[str, bytes]] = []
		self.import_exceptions: list[dict] = []
		self.pushed: list[ProfileUpdate] = []  # every profile change request created
		self.section_changes: list[SectionChange] = []  # list / photo change requests created
		self.documents: list[tuple[str, bytes, str]] = []  # files uploaded

	@classmethod
	def shared(cls) -> MockDARegistryClient:
		"""One instance per process so pushed outcomes are visible across calls."""
		if cls._instance is None:
			cls._instance = cls()
		return cls._instance

	@classmethod
	def reset(cls) -> None:
		cls._instance = None

	def get_da(self, da_id: str) -> DAReference:
		payload = self._records.get(da_id)
		if not payload:
			raise DANotFound(da_id)
		return to_da_reference(payload)

	def get_da_by_record_id(self, record_id: str) -> DAReference:
		for da_id, payload in self._records.items():
			if (payload.get("record_id") or mock_record_id(da_id)) == record_id:
				return to_da_reference(payload)
		raise DANotFound(record_id)

	def list_das(self, *, woreda: str | None = None, region: str | None = None) -> list[DAReference]:
		rows = []
		for payload in self._records.values():
			if woreda and payload.get("woreda") != woreda:
				continue
			if region and payload.get("region") != region:
				continue
			rows.append(to_da_reference(payload))
		return sorted(rows, key=lambda r: r.da_id)

	def push_profile_update(self, update: ProfileUpdate) -> IntegrationResult:
		# Same PCR name can push several sections; key by reference + change fields.
		outcome_key = f"{update.reference}:{','.join(sorted(update.changes))}"
		if outcome_key in self._outcomes:
			return self._outcomes[outcome_key]  # idempotent replay
		payload = self._records.get(update.da_id)
		if not payload:
			raise DANotFound(update.da_id)
		if "education_level" in update.changes:
			# The registry refuses education on Position and reporting (18 Nov 2026).
			return IntegrationResult(
				accepted=False,
				message="Change payload contains fields not allowed by section 'da_service_section_02': "
				"row 0: education_level",
				retryable=False,
				error_code="REQ-VAL-001",
			)
		self._apply_profile_changes(payload, update.changes)
		payload["version"] = int(payload.get("version") or 0) + 1
		self.pushed.append(update)
		result = IntegrationResult(
			accepted=True,
			external_reference=f"MOCK-{update.reference}-{len(self.pushed)}",
			message="accepted by mock registry",
			raw={"applied_at": datetime.now(UTC).isoformat(), "version": payload["version"]},
		)
		self._outcomes[outcome_key] = result
		return result

	@staticmethod
	def _apply_profile_changes(payload: dict, changes: dict) -> None:
		"""Write the registry-side change onto the fixture, as the registry would."""
		for key, value in changes.items():
			if key == "kebele":
				payload["assigned_kebele"] = value
			elif key == "geo_code_hierarchy_json":
				for row in (value or {}).get("hierarchy") or []:
					if row.get("level") in ("region", "zone", "woreda"):
						payload[row["level"]] = row.get("level_value_id")
			elif key in _PROFILE_KEYS:
				if key == "position":
					payload["position_code"] = value
					if value == "ADMIN":
						payload["reports_to"] = None  # hidden and emptied for ADMIN
				payload[_PROFILE_KEYS[key]] = value
			else:
				payload[key] = value
		names = [payload.get(k) for k in ("first_name", "father_name", "grandfather_name")]
		if any(k in changes for k in ("first_name", "father_name", "grandfather_name")) and any(names):
			payload["full_name"] = " ".join(n for n in names if n)

	def push_lifecycle_outcome(self, outcome: LifecycleOutcome) -> IntegrationResult:
		if outcome.reference in self._outcomes:
			return self._outcomes[outcome.reference]  # idempotent replay
		payload = self._records.get(outcome.da_id)
		if not payload:
			raise DANotFound(outcome.da_id)
		if outcome.new_active_status:
			payload["active_status"] = outcome.new_active_status
		if outcome.target_kebele:
			payload["assigned_kebele"] = outcome.target_kebele
		payload["version"] = int(payload.get("version") or 0) + 1
		result = IntegrationResult(
			accepted=True,
			external_reference=f"MOCK-{outcome.reference}",
			message="accepted by mock registry",
			raw={"applied_at": datetime.now(UTC).isoformat(), "version": payload["version"]},
		)
		self._outcomes[outcome.reference] = result
		return result

	def import_agents_file(self, filename: str, content: bytes) -> IntegrationResult:
		self.imports.append((filename, content))
		return IntegrationResult(
			accepted=True,
			external_reference=f"MOCK-IMPORT-{len(self.imports)}",
			message="queued by mock registry",
		)

	def list_import_exceptions(self, *, page: int = 1, page_size: int = 50) -> dict:
		start = (page - 1) * page_size
		return {
			"items": self.import_exceptions[start : start + page_size],
			"total": len(self.import_exceptions),
		}

	def upload_document(self, filename: str, content: bytes, content_type: str) -> str:
		self.documents.append((filename, content, content_type))
		return f"doc-up-{len(self.documents)}"

	def push_section_change(self, change: SectionChange) -> IntegrationResult:
		# Same PCR can push Certificates + Photo (+ lists); key by reference + section + rows.
		outcome_key = (
			f"{change.reference}:{change.section_id}:{change.section_register_id}:"
			f"{json.dumps(change.rows, sort_keys=True, default=str)}"
		)
		if outcome_key in self._outcomes:
			return self._outcomes[outcome_key]  # idempotent replay
		payload = self._records.get(change.da_id)
		if not payload:
			raise DANotFound(change.da_id)
		error = self._apply_section_change(payload, change)
		self.section_changes.append(change)
		if error:
			return IntegrationResult(accepted=False, message=error, retryable=False, error_code="REQ-VAL-000")
		result = IntegrationResult(
			accepted=True,
			external_reference=f"MOCK-{change.reference}-{len(self.section_changes)}",
			message="accepted by mock registry",
		)
		self._outcomes[outcome_key] = result
		return result

	@staticmethod
	def _apply_section_change(payload: dict, change: SectionChange) -> str | None:
		"""Apply list rows / the photo as the registry would; a refusal message or None."""
		if change.section_register_id is None:  # the photo on the identity section
			for row in change.rows:
				if "record_image_document_id" in row:
					payload["photo_document_id"] = row["record_image_document_id"]
					payload["photo_url"] = None
			return None
		if change.section_register_id == qualification_register_id():
			key, fields = (
				"qualifications",
				("education_level", "passout_year", "certificates"),
			)
		elif change.section_register_id == dependent_register_id():
			key, fields = "dependents", ("member_name", "relationship", "date_of_birth")
		else:
			return f"Unknown section register {change.section_register_id}"
		# Back to the registry's row shape, change, then shaped again as get_da answers.
		current = []
		for r in payload.get(key) or []:
			raw = {"internal_record_id": r["id"]}
			if key == "qualifications":
				raw.update({f: r.get(f) for f in fields})
			else:
				raw.update(
					{
						"member_name": r.get("name"),
						"relationship": r.get("relationship"),
						"date_of_birth": r.get("date_of_birth"),
					}
				)
			current.append(raw)
		for row in change.rows:
			action = row.get("edit_action")
			values = {f: row[f] for f in fields if f in row}
			if action == "ADD":
				current.append({"internal_record_id": f"{key[:4]}-{len(current) + 1:03d}-new", **values})
			elif action in ("UPDATE", "DELETE"):
				target = next(
					(r for r in current if r["internal_record_id"] == row.get("internal_record_id")), None
				)
				if not target:
					return f"No {key[:-1]} {row.get('internal_record_id')} on this DA"
				if action == "DELETE":
					current.remove(target)
				else:
					target.update(values)
			if len(values.get("certificates") or []) > 3:
				return "Certificates & documents: up to 3 files can be attached to one record. Remove one."
		if (
			key == "qualifications"
			and not current
			and payload.get("position_code")
			in (
				"DEVELOPMENT_AGENT",
				"SENIOR_DA",
			)
		):
			return "Education & Professional: add at least one row"
		payload[key] = qualification_rows(current) if key == "qualifications" else dependent_rows(current)
		return None

	def change_request_status(self, reference: str) -> str:
		# The mock applies a profile update at once, so it is already approved. Its own
		# references are known by prefix: the scheduler runs in another process, whose
		# fresh mock never saw the push.
		if not str(reference or "").startswith("MOCK-"):
			raise DANotFound(reference)
		return "Approved"

	def attribute_values(self, attribute_id: str) -> dict[str, str]:
		return dict(FIXTURE_ATTRIBUTES.get(attribute_id) or {})

	def document_links(self, document_ids: list[str]) -> dict[str, str]:
		return {d: f"https://minio.example.com/documents/{d}?X-Amz-Expires=3600" for d in document_ids if d}

	def geo_levels(self) -> list[dict]:
		return [{"level_id": "l0", "mnemonic": "country", "parent_level_id": None}] + [
			{"level_id": f"l{i + 1}", "mnemonic": mnemonic, "parent_level_id": f"l{i}"}
			for i, mnemonic in enumerate(GEO_LEVELS)
		]

	def geo_level_values(self, level_id: str, parent: str | None = None) -> list[dict]:
		index = int(str(level_id).lstrip("l")) - 1
		if index == -1:
			return [{"code": COUNTRY[0], "name": COUNTRY[1], "parent": None}]
		if not 0 <= index < len(GEO_LEVELS):
			return []
		return [
			{"code": code, "name": name, "parent": parent_code}
			for code, level, parent_code, name in FIXTURE_GEO
			if level == GEO_LEVELS[index] and (parent is None or parent_code == parent)
		]
