"""Typed shapes exchanged with the DA Registry.

These are *our* projection of registry data, not the registry's contract. Whatever the
final API looks like (OpenG2P Gen 2 directly or the Part 1 FastAPI services, still to be
confirmed), mapper.py translates into these and the rest of the app never sees raw
payloads. Keep them minimal: DA Services holds references and read models, never a
second DA master (HLD 2.2).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class DAReference:
	"""The slice of a DA record Part 2 needs to act on a DA."""

	da_id: str
	full_name: str
	active_status: str  # Active / On-leave / Separated (FSD 3.2.1 col 5)
	approval_status: str  # Draft / Awaiting review / Approved / Published (col 9)
	region: str | None = None
	zone: str | None = None
	woreda: str | None = None
	kebele: str | None = None
	education_tier: str | None = None
	fayda_status: str | None = None  # Verified / Pending / Mismatch (col 4)
	# Shown in the portal header, My Teams and Assignments (docs/api-da-screens.md 1.1, 2.12).
	phone: str | None = None
	specialisation: str | None = None
	joined_at: str | None = None  # ISO date the DA joined service
	farmer_count: int | None = None  # farmers linked to the DA's Kebele(s)
	email: str | None = None
	language: str | None = None  # en / am / om / ti
	photo_url: str | None = None
	photo_document_id: str | None = None  # the registry document behind photo_url
	# The DA record's lists (DA Registry #66), shaped by mapper.qualification_rows and
	# mapper.dependent_rows: Education & Professional records, family members.
	qualifications: list[dict] = field(default_factory=list)
	dependents: list[dict] = field(default_factory=list)
	# Identity and posting detail for the My Profile screen: the DA register's
	# da_details_tab. education_tier, specialisation, salutation, gender, marital_status
	# and position hold Master Data codes (DA_EDUCATION_LEVEL, DA_SPECIALISATION, PREFIX,
	# GENDER, MARITAL_STATUS, DA_POSITION); the location is by name as well as by code.
	salutation: str | None = None
	first_name: str | None = None
	father_name: str | None = None
	grandfather_name: str | None = None
	fayda_id: str | None = None
	gender: str | None = None
	marital_status: str | None = None
	birth_month_ec: int | None = None
	birth_month_name: str | None = None  # Ethiopian calendar month, e.g. Ginbot
	birth_year_ec: int | None = None
	telegram_number: str | None = None
	alternate_number: str | None = None
	home_address: str | None = None  # where the DA lives (one line); the location is where they work
	position: str | None = None  # DEVELOPMENT_AGENT, SENIOR_DA, SUPERVISOR, ADMIN, ...
	position_code: str | None = None  # the same code; the earlier name of the field
	# The DA-ID of the person this DA reports to (Position and reporting); none for ADMIN.
	reports_to: str | None = None
	# The main education record's passout year, copied onto the DA record by the registry.
	passout_year: int | None = None
	country: str | None = None
	region_name: str | None = None
	zone_name: str | None = None
	woreda_name: str | None = None
	kebele_name: str | None = None
	# The registry's own id of the record (a UUID): what IAM puts in the ``da_id`` claim and
	# User.da_registry_id holds. The DA-ID above is the number shown to people.
	record_id: str | None = None
	record_status: str | None = None  # as the registry says it: ACTIVE, INACTIVE, ARCHIVED
	# When and by whom (IAM user id) the record was last approved, and how it was created
	# (CSV_IMPORT, ...).
	last_approved_at: str | None = None
	last_approved_by: str | None = None
	source: str | None = None
	source_version: str | None = None  # registry record version, for optimistic checks
	fetched_at: datetime | None = None

	def to_dict(self) -> dict:
		d = asdict(self)
		if self.fetched_at:
			d["fetched_at"] = self.fetched_at.isoformat()
		return d


@dataclass(frozen=True)
class LifecycleOutcome:
	"""An approved Part 2 decision the registry must reflect (FSD 3.2.1: Active Status is
	set by Part 2 lifecycle; HLD 6.1: separation/retirement sync to MoA via the registry)."""

	da_id: str
	transition_type: str  # Transfer / Promotion / Leave / Retirement / Reactivation / Separation ...
	new_active_status: str | None
	effective_date: str  # ISO date
	reason: str
	approver: str
	reference: str  # our Lifecycle Transition name, for idempotency and audit
	target_kebele: str | None = None  # Transfer only


@dataclass(frozen=True)
class ProfileUpdate:
	"""A change to a DA's profile, approved in DA Services by the Supervisor and then the
	Administrator (FSD 3.7). ``changes`` keys are mapper.PROFILE_FIELDS keys."""

	da_id: str
	changes: dict  # registry field name -> new value
	approver: str
	reference: str  # our DA Profile Change Request name, for idempotency and audit


DA_PLACEHOLDER = "@DA"  # stands for the DA's internal record id in SectionChange.rows


@dataclass(frozen=True)
class SectionChange:
	"""A change request on one section, rows as the registry takes them (DA Registry #66).

	Used for the list sections (Education & Professional records with their certificates,
	family members) and for the photo. ``rows`` are the ``change_payload`` items; the value
	``DA_PLACEHOLDER`` is replaced by the DA's internal record id when the request is sent.
	"""

	da_id: str
	section_id: str
	section_register_id: str | None  # None: the DA register itself
	rows: list[dict]
	approver: str
	reference: str  # our DA Profile Change Request name


@dataclass(frozen=True)
class IntegrationResult:
	"""What came back from the registry for one command."""

	accepted: bool
	external_reference: str | None = None
	message: str | None = None
	retryable: bool = False
	raw: dict = field(default_factory=dict)
	error_code: str | None = None  # the registry's response_error_code on a refusal
