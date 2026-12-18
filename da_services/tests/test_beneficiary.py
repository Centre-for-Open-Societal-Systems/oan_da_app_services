"""Beneficiary API (api/v1/beneficiary.py): Beneficiary Segment list / create / update and
Farmer Beneficiary list / create.

Scope comes from Frappe User Permissions on DA Woreda (the doctype links Region / Zone /
Woreda / Kebele), so frappe.get_list and doc.insert() decide what each user sees and may
link to:
  DA_W01   Development Agent, User Permission DA Woreda ET04-W01
  DA_W02   Development Agent, User Permission DA Woreda ET03-W02
  EXEC     Executive: no read on Farmer Beneficiary at all
  ADMIN    OAN Administrator: creates and changes Beneficiary Segments (DocType permission)
"""

import json
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.permissions import add_user_permission
from frappe.tests import IntegrationTestCase
from PIL import Image

from da_services.api.v1 import beneficiary as api
from da_services.services import constants as C
from da_services.services import registry_documents, storage

TAG = "BENTEST"
CRITERIA = "Attended the training\nFollows the practice"
DA_W01 = "bentest-da-w01@da.local"
DA_W02 = "bentest-da-w02@da.local"
EXEC = "bentest-exec@da.local"
ADMIN = "bentest-admin@da.local"
USERS = (DA_W01, DA_W02, EXEC, ADMIN)

# Geo masters Farmer Beneficiary links to: (doctype, code, parent link, parent).
GEO = (
	("DA Country", "ET", None, None),
	("DA Region", "ET04", "country", "ET"),
	("DA Region", "ET03", "country", "ET"),
	("DA Zone", "ET04-Z01", "region", "ET04"),
	("DA Zone", "ET03-Z02", "region", "ET03"),
	("DA Woreda", "ET04-W01", "zone", "ET04-Z01"),
	("DA Woreda", "ET03-W02", "zone", "ET03-Z02"),
	("DA Kebele", "ET04-W01-K01", "woreda", "ET04-W01"),
	("DA Kebele", "ET03-W02-K01", "woreda", "ET03-W02"),
)
LOC_W01 = {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K01"}
LOC_W02 = {"region": "ET03", "zone": "ET03-Z02", "woreda": "ET03-W02", "kebele": "ET03-W02-K01"}


def _user(email, role):
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	if role not in frappe.get_roles(email):
		frappe.get_doc("User", email).add_roles(role)


def _ensure_geo():
	"""Create the GEO rows that are missing and reactivate inactive ones (shared rows: not deleted)."""
	for doctype, code, parent_field, parent in GEO:
		if frappe.db.exists(doctype, code):
			frappe.db.set_value(doctype, code, "is_active", 1, update_modified=False)
			continue
		level = doctype.removeprefix("DA ").lower()
		doc = {"doctype": doctype, f"{level}_code": code, f"{level}_name": code, "is_active": 1}
		if parent_field:
			doc[parent_field] = parent
		frappe.get_doc(doc).insert(ignore_permissions=True)


def _segment(title, short_desc="", is_active=1):
	return (
		frappe.get_doc(
			{
				"doctype": "Beneficiary Segment",
				"title": f"{TAG} {title}",
				"short_desc": short_desc,
				"eligibility_criteria": CRITERIA,
				"is_active": is_active,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def _beneficiary(farmer_id, segment, loc, farmer_name="Test Farmer"):
	frappe.get_doc(
		{
			"doctype": "Farmer Beneficiary",
			"user": "Administrator",
			"farmer_id": f"{TAG}-{farmer_id}",
			"farmer_name": farmer_name,
			"beneficiary_segment": segment,
			"confirmed_criteria": CRITERIA,
			**loc,
		}
	).insert(ignore_permissions=True)


def _farmers(*ids):
	"""The ``farmers`` body of POST /farmer-beneficiaries for these short ids."""
	return [
		{"farmer_id": f"{TAG}-{i}", "farmer_name": f"Farmer {i}", "confirmed_criteria": CRITERIA} for i in ids
	]


class _FakeS3:
	"""Garage stand-in: the objects it holds, by (bucket, key)."""

	def __init__(self):
		self.objects = {}

	def put_object(self, Bucket, Key, Body, ContentType):
		self.objects[(Bucket, Key)] = Body

	def delete_object(self, Bucket, Key):
		self.objects.pop((Bucket, Key), None)

	def generate_presigned_url(self, ClientMethod, Params=None, ExpiresIn=300):
		return f"https://garage.test/{Params['Bucket']}/{Params['Key']}"


def _png() -> bytes:
	out = BytesIO()
	Image.new("RGB", (1, 1)).save(out, "PNG")
	return out.getvalue()


@contextmanager
def _garage(file_name=None, content=None):
	"""Storage on a fake Garage; with ``file_name``, the request is multipart with that ``file`` part."""
	fake = _FakeS3()
	settings = SimpleNamespace(
		use_external_storage=1,
		s3_bucket="da-docs",
		s3_key_prefix="da-services",
		s3_endpoint="http://garage:3900",
		s3_region="us-east-1",
		s3_access_key="key",
		get_password=lambda *_a, **_k: "secret",
	)
	files = {"file": SimpleNamespace(filename=file_name, read=lambda: content)} if file_name else {}
	request = SimpleNamespace(files=files, get_json=lambda silent=True: None)
	with (
		patch.object(storage, "_get_settings", return_value=settings),
		patch.object(storage, "_s3_client", return_value=fake),
		patch.object(frappe.local, "request", request, create=True),
	):
		yield fake


def _code(response: dict):
	"""'ok' for a success envelope, else the error code."""
	return response.get("code") if response.get("status") == "error" else "ok"


def _commit():
	"""A failed call rolls the request back (handle_api_errors), so commit the fixtures
	first or a later assertion would run against an empty table."""
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def _cleanup():
	frappe.set_user("Administrator")
	frappe.db.delete("Farmer Beneficiary", {"farmer_id": ("like", f"{TAG}%")})
	frappe.db.delete("Beneficiary Segment", {"title": ("like", f"{TAG}%")})
	frappe.db.delete("User Permission", {"user": ("in", USERS)})
	frappe.clear_cache()
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def _counts(response: dict) -> dict:
	return {r["title"]: r.get("farmer_beneficiary_count") for r in response["data"]}


class TestBeneficiaryAPI(IntegrationTestCase):
	def setUp(self):
		_cleanup()
		_ensure_geo()
		_user(DA_W01, C.ROLE_DA)
		_user(DA_W02, C.ROLE_DA)
		_user(EXEC, C.ROLE_EXECUTIVE)
		_user(ADMIN, C.ROLE_ADMIN)
		add_user_permission("DA Woreda", "ET04-W01", DA_W01, ignore_permissions=True)
		add_user_permission("DA Woreda", "ET03-W02", DA_W02, ignore_permissions=True)

		self.seg_a = _segment("Alpha", short_desc="smallholder maize")
		self.seg_b = _segment("Beta", short_desc="dairy")
		self.seg_off = _segment("Off", is_active=0)
		_beneficiary("F1", self.seg_a, LOC_W01)
		_beneficiary("F2", self.seg_a, LOC_W01)
		_beneficiary("F3", self.seg_a, LOC_W02)
		_beneficiary("F4", self.seg_b, LOC_W02)
		frappe.clear_cache()
		_commit()

	def tearDown(self):
		_cleanup()

	# -- Beneficiary Segment create / update (DocType permission, Frappe validation) ------

	def _row(self, name):
		return frappe.db.get_value(
			"Beneficiary Segment", name, ["title", "short_desc", "long_desc", "is_active"], as_dict=True
		)

	def test_admin_creates_an_active_segment_by_default(self):
		frappe.set_user(ADMIN)
		res = api.create_beneficiary_segment(
			title=f"  {TAG} New  ",
			short_desc=" teff ",
			long_desc=" rows ",
			eligibility_criteria=" Attended the training \n\nFollows the practice\nAttended the training",
		)
		self.assertEqual(_code(res), "ok")
		data = res["data"]
		self.assertEqual(
			set(data),
			{
				"name",
				"title",
				"short_desc",
				"long_desc",
				"eligibility_criteria",
				"criteria_document_name",
				"is_active",
			},
		)
		self.assertEqual(data["eligibility_criteria"], CRITERIA)  # trimmed, no blank or repeated line
		self.assertTrue(data["name"].startswith("BS-"))
		self.assertEqual(
			(data["title"], data["short_desc"], data["long_desc"], data["is_active"]),
			(f"{TAG} New", "teff", "rows", 1),
		)
		frappe.set_user("Administrator")
		self.assertEqual(self._row(data["name"]).is_active, 1)
		self.assertIn(data["name"], [r["name"] for r in api.list_beneficiary_segments(search=TAG)["data"]])

	def test_create_can_start_inactive(self):
		frappe.set_user(ADMIN)
		res = api.create_beneficiary_segment(
			title=f"{TAG} Later", eligibility_criteria=CRITERIA, is_active=False
		)
		self.assertEqual(_code(res), "ok")
		self.assertEqual(res["data"]["is_active"], 0)
		self.assertNotIn(
			res["data"]["name"], [r["name"] for r in api.list_beneficiary_segments(search=TAG)["data"]]
		)

	def test_create_validates_the_title(self):
		frappe.set_user(ADMIN)
		for kwargs in (
			{},
			{"title": "   "},
			{"title": f"{TAG} " + "x" * 140},
			{"title": f"{TAG} Alpha"},  # taken by setUp
			{"title": f"{TAG} Ok", "short_desc": "y" * 141},
			{"title": f"{TAG} Ok", "eligibility_criteria": " \n "},
		):
			with self.subTest(**kwargs):
				res = api.create_beneficiary_segment(**{"eligibility_criteria": CRITERIA, **kwargs})
				self.assertEqual(_code(res), "VALIDATION_ERROR")
		frappe.set_user("Administrator")
		self.assertFalse(frappe.db.exists("Beneficiary Segment", {"title": f"{TAG} Ok"}))

	def test_a_criteria_document_stands_in_for_the_written_criteria(self):
		frappe.set_user(ADMIN)
		with _garage("rules.png", _png()) as fake:
			res = api.create_beneficiary_segment(title=f"{TAG} Doc")
			self.assertEqual(_code(res), "ok")
			name = res["data"]["name"]
			self.assertEqual(
				(res["data"]["criteria_document_name"], res["data"]["eligibility_criteria"]),
				("rules.png", None),
			)
			self.assertEqual(len(fake.objects), 1)
			first = next(iter(fake.objects))
			# Whoever may read the segment opens it through the common document API.
			frappe.set_user(DA_W01)
			link = registry_documents.document_link(document_id=name, registry="da-services")
			self.assertEqual(
				(link["document_id"], link["url"]), (name, f"https://garage.test/{first[0]}/{first[1]}")
			)
			frappe.set_user(EXEC)
			with self.assertRaises(frappe.PermissionError):
				registry_documents.document_link(document_id=name, registry="da-services")
		_commit()
		# A farmer is added with the document confirmed, by its file name.
		frappe.set_user(DA_W01)
		for confirmed, code in ((CRITERIA, "VALIDATION_ERROR"), ("Document: rules.png", "ok")):
			farmers = [{**_farmers("D1")[0], "confirmed_criteria": confirmed}]
			res = api.create_farmer_beneficiary(farmers=farmers, beneficiary_segment=name, **LOC_W01)
			self.assertEqual(_code(res), code)
		frappe.set_user(ADMIN)
		with _garage("rules-v2.png", _png()) as fake:
			fake.objects[first] = b"old"
			res = api.update_beneficiary_segment(name)
			self.assertEqual(res["data"]["criteria_document_name"], "rules-v2.png")
			self.assertEqual(len(fake.objects), 1)  # the replaced file is deleted
			second = next(iter(fake.objects))
			self.assertNotEqual(second, first)
		_commit()
		with _garage() as fake:
			fake.objects[second] = b"kept"
			# Text and a document together are refused, and so is a segment left with neither.
			for kwargs in ({"eligibility_criteria": CRITERIA}, {"remove_document": "true"}):
				self.assertEqual(_code(api.update_beneficiary_segment(name, **kwargs)), "VALIDATION_ERROR")
			self.assertEqual(list(fake.objects), [second])
			# Changing to written criteria takes the document off.
			res = api.update_beneficiary_segment(name, eligibility_criteria=CRITERIA, remove_document="true")
			self.assertEqual(
				(res["data"]["criteria_document_name"], res["data"]["eligibility_criteria"]), (None, CRITERIA)
			)
			self.assertFalse(fake.objects)
			with self.assertRaises(frappe.DoesNotExistError):
				registry_documents.document_link(document_id=name, registry="da-services")

	def test_a_document_of_another_type_or_unreadable_saves_nothing(self):
		frappe.set_user(ADMIN)
		for file_name, content in (("rules.mp3", b"ID3"), ("rules", _png()), ("rules.png", b"not an image")):
			with self.subTest(file_name=file_name), _garage(file_name, content) as fake:
				self.assertEqual(
					_code(api.create_beneficiary_segment(title=f"{TAG} Doc")), "VALIDATION_ERROR"
				)
				self.assertFalse(fake.objects)
		# The segment itself is refused (title taken; text and a document together): the stored file is deleted again.
		for kwargs in ({"title": f"{TAG} Alpha"}, {"title": f"{TAG} Doc", "eligibility_criteria": CRITERIA}):
			with self.subTest(**kwargs), _garage("rules.png", _png()) as fake:
				self.assertEqual(_code(api.create_beneficiary_segment(**kwargs)), "VALIDATION_ERROR")
				self.assertFalse(fake.objects)
		frappe.set_user("Administrator")
		self.assertFalse(frappe.db.exists("Beneficiary Segment", {"title": f"{TAG} Doc"}))

	def test_create_and_update_need_the_doctype_permission(self):
		for user in (DA_W01, EXEC):
			with self.subTest(user=user):
				frappe.set_user(user)
				created = api.create_beneficiary_segment(title=f"{TAG} By {user}")
				self.assertEqual(_code(created), "PERMISSION_DENIED")
				changed = api.update_beneficiary_segment(self.seg_a, is_active=False)
				self.assertEqual(_code(changed), "PERMISSION_DENIED")
		frappe.set_user("Administrator")
		self.assertFalse(frappe.db.exists("Beneficiary Segment", {"title": ("like", f"{TAG} By %")}))
		self.assertEqual(self._row(self.seg_a).is_active, 1)

	def test_admin_switches_a_segment_off_and_on(self):
		frappe.set_user(ADMIN)
		off = api.update_beneficiary_segment(self.seg_a, is_active=False)
		self.assertEqual(_code(off), "ok")
		self.assertEqual(off["data"]["is_active"], 0)
		self.assertNotIn(self.seg_a, [r["name"] for r in api.list_beneficiary_segments(search=TAG)["data"]])
		# Its Farmer Beneficiaries stay, and the other fields are untouched.
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.count("Farmer Beneficiary", {"beneficiary_segment": self.seg_a}), 3)
		self.assertEqual(self._row(self.seg_a).short_desc, "smallholder maize")
		frappe.set_user(ADMIN)
		on = api.update_beneficiary_segment(self.seg_a, is_active="true")
		self.assertEqual(on["data"]["is_active"], 1)
		self.assertIn(self.seg_a, [r["name"] for r in api.list_beneficiary_segments(search=TAG)["data"]])

	def test_admin_updates_only_what_is_sent_and_clears_an_emptied_description(self):
		frappe.set_user(ADMIN)
		res = api.update_beneficiary_segment(
			self.seg_a, title=f" {TAG} Alpha 2 ", short_desc="", long_desc="long"
		)
		self.assertEqual(_code(res), "ok")
		frappe.set_user("Administrator")
		row = self._row(self.seg_a)
		self.assertEqual(
			(row.title, row.short_desc or "", row.long_desc, row.is_active), (f"{TAG} Alpha 2", "", "long", 1)
		)
		# Saving a segment under its own title is not a duplicate.
		frappe.set_user(ADMIN)
		self.assertEqual(_code(api.update_beneficiary_segment(self.seg_a, title=f"{TAG} Alpha 2")), "ok")

	def test_update_validates_its_input(self):
		frappe.set_user(ADMIN)
		for kwargs in (
			{"title": "  "},
			{"title": f"{TAG} Beta"},  # another segment's title
			{"short_desc": "y" * 141},
			{"eligibility_criteria": " "},
		):
			with self.subTest(**kwargs):
				self.assertEqual(
					_code(api.update_beneficiary_segment(self.seg_a, **kwargs)), "VALIDATION_ERROR"
				)
		self.assertEqual(_code(api.update_beneficiary_segment("BS-NOPE", is_active=False)), "NOT_FOUND")
		frappe.set_user("Administrator")
		self.assertEqual(self._row(self.seg_a).title, f"{TAG} Alpha")

	def test_admin_list_can_include_inactive_segments(self):
		frappe.set_user(ADMIN)
		res = api.list_beneficiary_segments(search=TAG, include_inactive="true")
		self.assertEqual(_code(res), "ok")
		self.assertTrue(res["meta"]["include_inactive"])
		active = {r["name"]: r["is_active"] for r in res["data"]}
		self.assertEqual(active, {self.seg_a: 1, self.seg_b: 1, self.seg_off: 0})
		self.assertEqual(res["meta"]["total"], 3)

	def test_include_inactive_is_ignored_without_write_permission(self):
		for user in (DA_W01, EXEC):
			with self.subTest(user=user):
				frappe.set_user(user)
				res = api.list_beneficiary_segments(search=TAG, include_inactive="true")
				self.assertFalse(res["meta"]["include_inactive"])
				self.assertEqual({r["name"] for r in res["data"]}, {self.seg_a, self.seg_b})
				self.assertNotIn("is_active", res["data"][0])

	# -- Beneficiary Segment list -------------------------------------------------------

	def test_segments_lists_only_active_rows(self):
		res = api.list_beneficiary_segments(search=TAG)
		self.assertEqual(_code(res), "ok")
		names = {r["name"] for r in res["data"]}
		self.assertEqual(names, {self.seg_a, self.seg_b})
		self.assertEqual(res["meta"]["total"], 2)
		self.assertEqual(
			set(res["data"][0]),
			{"name", "title", "short_desc", "long_desc", "eligibility_criteria", "criteria_document_name"},
		)

	def test_segments_search_matches_title_and_short_desc(self):
		by_title = api.list_beneficiary_segments(search=f"{TAG} Beta")
		self.assertEqual([r["name"] for r in by_title["data"]], [self.seg_b])
		by_desc = api.list_beneficiary_segments(search="smallholder")
		self.assertIn(self.seg_a, [r["name"] for r in by_desc["data"]])
		self.assertNotIn(self.seg_b, [r["name"] for r in by_desc["data"]])
		self.assertEqual(by_title["meta"]["search"], f"{TAG} Beta")

	def test_segments_paginate_newest_first(self):
		first = api.list_beneficiary_segments(search=TAG, limit=1, start=0)
		second = api.list_beneficiary_segments(search=TAG, limit=1, start=1)
		self.assertEqual([r["name"] for r in first["data"]], [self.seg_b])
		self.assertEqual([r["name"] for r in second["data"]], [self.seg_a])
		self.assertEqual(first["meta"]["total"], 2)
		self.assertEqual((first["meta"]["limit"], second["meta"]["start"]), (1, 1))

	def test_segments_reject_bad_paging(self):
		for kwargs in ({"limit": "abc"}, {"limit": 0}, {"limit": 501}, {"start": -1}):
			with self.subTest(**kwargs):
				self.assertEqual(_code(api.list_beneficiary_segments(**kwargs)), "VALIDATION_ERROR")

	def test_segments_without_get_count_have_no_count(self):
		for value in (None, "false", "0"):
			with self.subTest(get_count=value):
				res = api.list_beneficiary_segments(search=TAG, get_count=value)
				self.assertFalse(res["meta"]["get_count"])
				self.assertNotIn("farmer_beneficiary_count", res["data"][0])

	def test_segments_get_count_counts_linked_beneficiaries(self):
		for value in ("true", "1", True):
			with self.subTest(get_count=value):
				res = api.list_beneficiary_segments(search=TAG, get_count=value)
				self.assertTrue(res["meta"]["get_count"])
				self.assertEqual(_counts(res), {f"{TAG} Alpha": 3, f"{TAG} Beta": 1})

	def test_segments_get_count_is_zero_for_an_unused_segment(self):
		seg_c = _segment("Gamma")
		res = api.list_beneficiary_segments(search=f"{TAG} Gamma", get_count="true")
		self.assertEqual([(r["name"], r["farmer_beneficiary_count"]) for r in res["data"]], [(seg_c, 0)])

	def test_segments_get_count_follows_user_permissions(self):
		frappe.set_user(DA_W01)
		self.assertEqual(
			_counts(api.list_beneficiary_segments(search=TAG, get_count="true")),
			{f"{TAG} Alpha": 2, f"{TAG} Beta": 0},
		)
		frappe.set_user(DA_W02)
		self.assertEqual(
			_counts(api.list_beneficiary_segments(search=TAG, get_count="true")),
			{f"{TAG} Alpha": 1, f"{TAG} Beta": 1},
		)

	def test_segments_get_count_is_null_without_read_on_farmer_beneficiary(self):
		frappe.set_user(EXEC)
		res = api.list_beneficiary_segments(search=TAG, get_count="true")
		self.assertEqual(_code(res), "ok")
		self.assertEqual(_counts(res), {f"{TAG} Alpha": None, f"{TAG} Beta": None})

	# -- Farmer Beneficiary list ----------------------------------------------------------

	def test_beneficiaries_list_and_filter(self):
		res = api.list_farmer_beneficiaries(beneficiary_segment=self.seg_a)
		self.assertEqual(_code(res), "ok")
		self.assertEqual({r["farmer_id"] for r in res["data"]}, {f"{TAG}-F1", f"{TAG}-F2", f"{TAG}-F3"})
		self.assertEqual(res["meta"]["total"], 3)
		self.assertEqual(res["meta"]["filters"], {"beneficiary_segment": self.seg_a})

		one = api.list_farmer_beneficiaries(farmer_id=f"{TAG}-F4")
		self.assertEqual(
			[(r["farmer_id"], r["farmer_name"], r["woreda"]) for r in one["data"]],
			[(f"{TAG}-F4", "Test Farmer", "ET03-W02")],
		)

	def test_beneficiaries_list_paginates(self):
		res = api.list_farmer_beneficiaries(beneficiary_segment=self.seg_a, limit=2, start=0)
		self.assertEqual(len(res["data"]), 2)
		self.assertEqual(res["meta"]["total"], 3)
		rest = api.list_farmer_beneficiaries(beneficiary_segment=self.seg_a, limit=2, start=2)
		self.assertEqual(len(rest["data"]), 1)
		self.assertEqual(_code(api.list_farmer_beneficiaries(limit=0)), "VALIDATION_ERROR")

	def test_beneficiaries_list_follows_user_permissions(self):
		frappe.set_user(DA_W01)
		res = api.list_farmer_beneficiaries(beneficiary_segment=self.seg_a)
		self.assertEqual({r["farmer_id"] for r in res["data"]}, {f"{TAG}-F1", f"{TAG}-F2"})
		self.assertEqual(res["meta"]["total"], 2)

	def test_beneficiaries_list_needs_read_permission(self):
		frappe.set_user(EXEC)
		self.assertEqual(_code(api.list_farmer_beneficiaries()), "PERMISSION_DENIED")

	# -- Farmer Beneficiary bulk create ---------------------------------------------------

	def _create(self, farmers, segment=None, loc=None):
		return api.create_farmer_beneficiary(
			farmers=farmers, beneficiary_segment=segment or self.seg_b, **(loc or LOC_W01)
		)

	def _exists(self, farmer_id):
		return frappe.db.exists("Farmer Beneficiary", {"farmer_id": f"{TAG}-{farmer_id}"})

	def test_create_makes_one_row_per_farmer_with_caller_as_user(self):
		frappe.set_user(DA_W01)
		res = self._create(_farmers("N1", "N2", "N3"))
		self.assertEqual(_code(res), "ok")
		created = res["data"]["created"]
		self.assertEqual(
			[(r["farmer_id"], r["farmer_name"]) for r in created],
			[(f"{TAG}-N1", "Farmer N1"), (f"{TAG}-N2", "Farmer N2"), (f"{TAG}-N3", "Farmer N3")],
		)
		self.assertEqual(
			frappe.db.get_value("Farmer Beneficiary", created[0]["name"], "farmer_name"), "Farmer N1"
		)
		self.assertTrue(all(r["user"] == DA_W01 for r in created))
		self.assertTrue(all(r["beneficiary_segment"] == self.seg_b for r in created))
		self.assertTrue(all(r["woreda"] == "ET04-W01" for r in created))
		self.assertEqual(res["data"]["skipped"], [])
		self.assertEqual(res["meta"], {**res["meta"], "requested": 3, "created": 3, "skipped": 0})

	def test_create_accepts_a_json_list_string(self):
		res = self._create(json.dumps(_farmers("N1", "N2")))
		self.assertEqual(res["meta"]["created"], 2)

	def test_create_trims_and_keeps_the_first_entry_of_a_repeated_id(self):
		farmers = [
			{"farmer_id": f"{TAG}-N1", "farmer_name": "  First  ", "confirmed_criteria": CRITERIA},
			{"farmer_id": f" {TAG}-N1 ", "farmer_name": "Second"},
			*_farmers("N2"),
		]
		res = self._create(farmers)
		self.assertEqual(
			[(r["farmer_id"], r["farmer_name"]) for r in res["data"]["created"]],
			[(f"{TAG}-N1", "First"), (f"{TAG}-N2", "Farmer N2")],
		)
		self.assertEqual(res["meta"]["requested"], 2)

	def test_create_skips_farmers_already_in_the_segment(self):
		# F1 and F2 are already in segment A; F4 is in segment B only.
		res = self._create(_farmers("F1", "F4", "N1"), segment=self.seg_a)
		self.assertEqual(_code(res), "ok")
		self.assertEqual([r["farmer_id"] for r in res["data"]["created"]], [f"{TAG}-F4", f"{TAG}-N1"])
		self.assertEqual(res["data"]["skipped"], [f"{TAG}-F1"])
		self.assertEqual(frappe.db.count("Farmer Beneficiary", {"farmer_id": f"{TAG}-F1"}), 1)

	def test_a_farmer_is_in_a_segment_only_once_from_any_path(self):
		# F1 is in segment A already; F4 is in segment B only.
		with self.assertRaises(frappe.DuplicateEntryError):
			_beneficiary("F1", self.seg_a, LOC_W02)
		with self.assertRaises(frappe.DuplicateEntryError):
			_beneficiary("F1  ", self.seg_a, LOC_W01)  # trailing spaces are stripped
		_beneficiary("F4", self.seg_a, LOC_W02)  # the same farmer in another segment is fine
		# Moving a row into a segment the farmer is already in is refused too
		row = frappe.get_doc(
			"Farmer Beneficiary", {"farmer_id": f"{TAG}-F4", "beneficiary_segment": self.seg_b}
		)
		row.beneficiary_segment = self.seg_a
		with self.assertRaises(frappe.DuplicateEntryError):
			row.save(ignore_permissions=True)
		# Re-saving a row as it is is not a duplicate
		frappe.get_doc("Farmer Beneficiary", {"farmer_id": f"{TAG}-F1"}).save(ignore_permissions=True)

	def test_a_farmer_name_is_required_from_any_path(self):
		for name in (None, "", "   "):
			with self.subTest(farmer_name=name):
				with self.assertRaises(frappe.MandatoryError):
					_beneficiary("N1", self.seg_a, LOC_W01, farmer_name=name)
		self.assertFalse(self._exists("N1"))

	def test_create_when_every_farmer_is_already_in_the_segment(self):
		res = self._create(_farmers("F1", "F2"), segment=self.seg_a)
		self.assertEqual(_code(res), "ok")
		self.assertEqual(res["data"], {"created": [], "skipped": [f"{TAG}-F1", f"{TAG}-F2"]})

	def test_create_lists_missing_fields(self):
		res = api.create_farmer_beneficiary(region="ET04")
		self.assertEqual(_code(res), "VALIDATION_ERROR")
		for field in ("farmers", "zone", "woreda", "kebele", "beneficiary_segment"):
			self.assertIn(field, res["message"])
		empty = self._create([])
		self.assertEqual(_code(empty), "VALIDATION_ERROR")
		self.assertIn("farmers", empty["message"])

	def test_create_rejects_a_bad_farmers_shape(self):
		bad = (
			"FR-1",
			"not json [",
			{"a": 1},
			[["FR-1"]],
			[None],
			[f"{TAG}-N1"],  # a bare id: no name
			[{"farmer_id": f"{TAG}-N1"}],
			[{"farmer_id": f"{TAG}-N1", "farmer_name": "   "}],
			[{"farmer_id": f"{TAG}-N1", "farmer_name": 7}],
			[{"farmer_name": "No id"}],
			[{"farmer_id": "  ", "farmer_name": "Blank id"}],
			[
				{
					"farmer_id": f"{TAG}-N1",
					"farmer_name": "N1",
					"confirmed_criteria": ["Attended the training"],
				}
			],
		)
		for value in bad:
			with self.subTest(farmers=value):
				self.assertEqual(_code(self._create(value)), "VALIDATION_ERROR")
		self.assertFalse(self._exists("N1"))

	def test_create_names_the_farmer_with_no_name(self):
		res = self._create([*_farmers("N1"), {"farmer_id": f"{TAG}-N2"}])
		self.assertEqual(_code(res), "VALIDATION_ERROR")
		self.assertIn(f"farmers[1] ({TAG}-N2) needs a farmer_name", res["message"])
		self.assertFalse(self._exists("N1"))

	def test_create_refuses_the_former_farmer_ids(self):
		res = api.create_farmer_beneficiary(
			farmer_ids=[f"{TAG}-N1"], beneficiary_segment=self.seg_b, **LOC_W01
		)
		self.assertEqual(_code(res), "VALIDATION_ERROR")
		self.assertIn("farmer_ids is no longer accepted", res["message"])
		self.assertFalse(self._exists("N1"))

	def test_create_caps_the_batch_size(self):
		res = self._create(_farmers(*(f"X{i}" for i in range(api.MAX_BULK + 1))))
		self.assertEqual(_code(res), "VALIDATION_ERROR")
		self.assertFalse(self._exists("X0"))

	def test_create_rejects_inactive_or_unknown_segment(self):
		for segment in (self.seg_off, "BS-NOPE"):
			with self.subTest(segment=segment):
				self.assertEqual(_code(self._create(_farmers("N1"), segment=segment)), "VALIDATION_ERROR")
		self.assertFalse(self._exists("N1"))

	def test_create_outside_the_users_woreda_creates_nothing(self):
		frappe.set_user(DA_W01)
		res = self._create(_farmers("N1", "N2"), segment=self.seg_a, loc=LOC_W02)
		self.assertNotEqual(_code(res), "ok")
		frappe.set_user("Administrator")
		self.assertFalse(self._exists("N1"))
		self.assertFalse(self._exists("N2"))

	def test_create_failure_mid_batch_rolls_back_the_whole_batch(self):
		# N1 inserts; the second id is longer than the Data field allows and fails on insert.
		# The row already inserted for N1 must not survive.
		res = self._create(_farmers("N1", "X" * 200))
		self.assertNotEqual(_code(res), "ok")
		self.assertFalse(self._exists("N1"))

	# -- Eligibility criteria -------------------------------------------------------------

	def test_create_needs_every_current_criterion_confirmed(self):
		for confirmed in (None, "", "Attended the training", "An older text\nFollows the practice"):
			with self.subTest(confirmed=confirmed):
				farmers = [*_farmers("N1"), {**_farmers("N2")[0], "confirmed_criteria": confirmed}]
				res = self._create(farmers)
				self.assertEqual(_code(res), "VALIDATION_ERROR")
				self.assertIn(f"{TAG}-N2", res["message"])
				self.assertFalse(self._exists("N1"))

	def test_a_segment_from_before_the_criteria_takes_no_farmers_but_can_be_switched(self):
		frappe.db.set_value("Beneficiary Segment", self.seg_b, "eligibility_criteria", None)
		_commit()
		res = self._create(_farmers("N1"))
		self.assertEqual(_code(res), "VALIDATION_ERROR")
		self.assertIn("no eligibility criteria", res["message"])
		self.assertEqual(_code(api.update_beneficiary_segment(self.seg_b, is_active=False)), "ok")

	def test_the_confirmed_criteria_stay_as_they_were_confirmed(self):
		name = self._create(_farmers("N1"))["data"]["created"][0]["name"]
		self.assertEqual(
			_code(api.update_beneficiary_segment(self.seg_b, eligibility_criteria="A new rule")), "ok"
		)
		listed = api.list_farmer_beneficiaries(farmer_id=f"{TAG}-N1")["data"]
		self.assertEqual([r["confirmed_criteria"] for r in listed], [CRITERIA])
		doc = frappe.get_doc("Farmer Beneficiary", name)
		doc.save()  # an existing row is not asked for the new criteria
		doc.confirmed_criteria = "A new rule"
		with self.assertRaises(frappe.CannotChangeConstantError):
			doc.save()

	def test_create_needs_create_permission(self):
		frappe.set_user(EXEC)
		self.assertEqual(_code(self._create(_farmers("N1"), segment=self.seg_a)), "PERMISSION_DENIED")
