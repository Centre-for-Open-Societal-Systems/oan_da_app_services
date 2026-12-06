"""Registry intake form by ``form_name`` (DA Services Settings): render, save, finalize, and read the register."""

from .client import (
	FINALIZE_PATH,
	FORMS,
	RENDER_PATH,
	SAVE_PATH,
	SEARCH_PATH,
	SECTION_RECORDS_PATH,
	RegistryForm,
	finalize_intake_submission,
	get_section_records,
	render_intake_form,
	save_intake_section,
	search_register,
)

__all__ = [
	"FINALIZE_PATH",
	"FORMS",
	"RENDER_PATH",
	"SAVE_PATH",
	"SEARCH_PATH",
	"SECTION_RECORDS_PATH",
	"RegistryForm",
	"finalize_intake_submission",
	"get_section_records",
	"render_intake_form",
	"save_intake_section",
	"search_register",
]
