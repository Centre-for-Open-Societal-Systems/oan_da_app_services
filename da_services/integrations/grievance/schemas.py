"""Typed shapes DA Services sends to the OAN Grievance Service.

Responses are not projected into these shapes: the client returns the upstream
``data`` payload as it arrives and the DA routes pass it on untouched. Only the
outbound submission/action shapes and the evidence upload file live here.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class EvidenceFile:
	"""One document to attach to a grievance."""

	file_name: str
	content: bytes
	mime_type: str | None = None


@dataclass(frozen=True)
class GrievanceSubmission:
	"""Payload DA Services sends to create a grievance on behalf of a DA or supervisor."""

	complainant_id: str
	complainant_name: str
	complainant_role: str
	region: str | None = None
	woreda: str | None = None
	category: str = ""
	subcategory: str = ""
	subject: str = ""
	description: str = ""
	raised_for: str = "Self"
	farmer_id: str | None = None
	files: list[EvidenceFile] = field(default_factory=list)
	client_submission_uuid: str | None = None
	submitter_type: str = ""
	submitter_name: str | None = None
	contact_mobile: str | None = None
	contact_email: str | None = None
	administrative_area: str | None = None
	administrative_unit: str | None = None
	service_category: str | None = None
	grievance_type: str | None = None
	desired_outcome: str | None = None
	is_anonymous: bool = False
	consent_given: bool = True
	skip_duplicate_check: bool = False

	def to_dict(self) -> dict:
		data = asdict(self)
		# Bytes are not part of the display projection; keep file names only.
		data["files"] = [f.file_name for f in self.files]
		return data


@dataclass(frozen=True)
class GrievanceAction:
	"""An action taken on a grievance ticket (resolve, escalate, add note, etc.)."""

	ticket_id: str
	action_type: str
	comment: str = ""
	resolution: str | None = None
	assigned_to: str | None = None

	def to_dict(self) -> dict:
		return asdict(self)


@dataclass(frozen=True)
class GrievanceResult:
	"""What came back from the grievance service for a write operation."""

	accepted: bool
	ticket_id: str | None = None
	ticket_number: str | None = None
	message: str | None = None
	retryable: bool = False
	attachments: list[dict] = field(default_factory=list)
	raw: dict = field(default_factory=dict)
