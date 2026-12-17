"""Knowledge Base: doctypes (KB Article / KB Video / KB Send Log / KB Category) and the REST handlers."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from da_services.api.v1 import knowledge_base_articles as article_api
from da_services.api.v1 import knowledge_base_categories as category_api
from da_services.api.v1 import knowledge_base_videos as video_api
from da_services.da_services.doctype.kb_video.kb_video import parse_youtube_id
from da_services.integrations.knowledge_base import common
from da_services.services import constants as C
from da_services.tests.fixtures import as_user

TAG = "KBTEST"
CATEGORY = f"{TAG} Cat"  # unique category_name label (document name is auto KB-CAT-#####)
CATEGORY_OFF = f"{TAG} Cat Off"  # disabled
SOURCE = f"{TAG} Src"
WRITER = "kbtest-admin@da.local"  # OAN Administrator
SUPERVISOR = "kbtest-sup-w01@da.local"  # Supervisor, Woreda ET04-W01
EXECUTIVE = "kbtest-exec-et04@da.local"  # Executive, Region-only grant ET04
COMMS = "kbtest-comms@da.local"  # Communications Officer: read only
READER_W01 = "kbtest-da-w01@da.local"  # Woreda ET04-W01 (Region ET04)
READER_W02 = "kbtest-da-w02@da.local"  # Woreda ET03-W02 (Region ET03)
USERS = (WRITER, SUPERVISOR, EXECUTIVE, COMMS, READER_W01, READER_W02)

# Geo masters the audience scopes and RBAC scopes link to: (doctype, code, parent link, parent).
W01_PATH = {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01"}
GEO = (
	("DA Country", "ET", None, None),
	("DA Region", "ET04", "country", "ET"),
	("DA Region", "ET03", "country", "ET"),
	("DA Zone", "ET04-Z01", "region", "ET04"),
	("DA Zone", "ET04-Z02", "region", "ET04"),
	("DA Zone", "ET03-Z02", "region", "ET03"),
	("DA Woreda", "ET04-W01", "zone", "ET04-Z01"),
	("DA Woreda", "ET04-W09", "zone", "ET04-Z02"),
	("DA Woreda", "ET03-W02", "zone", "ET03-Z02"),
	("DA Kebele", "ET04-W01-K01", "woreda", "ET04-W01"),
)

EN = {"language": "EN", "title": "en title", "summary": "en summary", "body": "<p>en</p>"}
AM = {"language": "አማ", "title": "am title", "summary": "am summary", "body": "<p>am</p>"}


def _user(email, role):
	if not frappe.db.exists("User", email):
		u = frappe.new_doc("User")
		u.email = email
		u.first_name = email.split("@")[0]
		u.send_welcome_email = 0
		u.insert(ignore_permissions=True, ignore_links=True)
	if role not in frappe.get_roles(email):
		frappe.get_doc("User", email).add_roles(role)


def _grant(user, role, **kw):
	doc = frappe.new_doc("DA RBAC Assignment")
	doc.user = user
	doc.role = role
	doc.effective_from = today()
	for k, v in kw.items():
		setattr(doc, k, v)
	doc.insert(ignore_permissions=True, ignore_links=True)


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


def _code(response: dict):
	"""'ok' for a success envelope, else the error code."""
	return response.get("code") if response.get("status") == "error" else "ok"


def _category_id(category_name: str = CATEGORY) -> str:
	return frappe.db.get_value("KB Category", {"category_name": category_name}, "name")


def _article(**kw):
	body = {
		"title": f"{TAG} article",
		"summary": "s",
		"category": _category_id(),
		"languages": [EN],
	}
	body.update(kw)
	return article_api.create_article(**body)


def _video(**kw):
	body = {
		"title": f"{TAG} video",
		"youtube_url": "https://youtu.be/dQw4w9WgXcQ",
		"category": _category_id(),
	}
	body.update(kw)
	return video_api.create_video(**body)


def _commit():
	"""A denied or failed call rolls the request back (handle_api_errors), so commit the
	fixtures first or a later assertion would run against an empty table."""
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def _cleanup():
	frappe.set_user("Administrator")
	names = frappe.get_all("KB Article", filters={"title": ("like", f"{TAG}%")}, pluck="name")
	for dt in ("KB Send Log",):
		frappe.db.delete(dt, {"article": ("in", names or ["__none__"])})
	for dt in ("KB Article", "KB Video"):
		for n in frappe.get_all(dt, filters={"title": ("like", f"{TAG}%")}, pluck="name"):
			frappe.delete_doc(dt, n, force=True, ignore_permissions=True)
	frappe.db.delete("DA RBAC Assignment", {"user": ("in", USERS)})
	frappe.db.delete("User Permission", {"user": ("in", USERS), "allow": "User"})
	for name in frappe.get_all("KB Category", filters={"category_name": ("like", f"{TAG}%")}, pluck="name"):
		frappe.delete_doc("KB Category", name, force=True, ignore_permissions=True)
	if frappe.db.exists("KB Source", SOURCE):
		frappe.delete_doc("KB Source", SOURCE, force=True, ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


class TestKnowledgeBase(IntegrationTestCase):
	def setUp(self):
		_cleanup()
		_ensure_geo()
		frappe.get_doc({"doctype": "KB Category", "category_name": CATEGORY}).insert()
		frappe.get_doc({"doctype": "KB Category", "category_name": CATEGORY_OFF, "enabled": 0}).insert()
		frappe.get_doc({"doctype": "KB Source", "source_name": SOURCE}).insert()
		_user(WRITER, C.ROLE_ADMIN)
		_user(SUPERVISOR, C.ROLE_SUPERVISOR)
		_user(EXECUTIVE, C.ROLE_EXECUTIVE)
		_user(COMMS, C.ROLE_COMMS)
		_user(READER_W01, C.ROLE_DA)
		_user(READER_W02, C.ROLE_DA)
		_grant(WRITER, C.ROLE_ADMIN)
		_grant(SUPERVISOR, C.ROLE_SUPERVISOR, region_scope="ET04", woreda_scope="ET04-W01")
		_grant(EXECUTIVE, C.ROLE_EXECUTIVE, region_scope="ET04")
		_grant(COMMS, C.ROLE_COMMS)
		_grant(READER_W01, C.ROLE_DA, da_id="DA-KB0001", region_scope="ET04", woreda_scope="ET04-W01")
		_grant(READER_W02, C.ROLE_DA, da_id="DA-KB0002", region_scope="ET03", woreda_scope="ET03-W02")
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.set_user("Administrator")

	def tearDown(self):
		_cleanup()

	# -- YouTube parsing -----------------------------------------------------------

	def test_parse_youtube_id_accepts_common_url_shapes(self):
		vid = "dQw4w9WgXcQ"
		for url in (
			f"https://www.youtube.com/watch?v={vid}",
			f"https://www.youtube.com/watch?feature=share&v={vid}",
			f"https://youtu.be/{vid}",
			f"https://www.youtube.com/embed/{vid}",
			f"https://www.youtube.com/shorts/{vid}",
			f"  {vid}  ",
		):
			self.assertEqual(parse_youtube_id(url), vid, url)

	def test_parse_youtube_id_rejects_garbage(self):
		for url in (None, "", "nope", "https://example.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/short"):
			self.assertIsNone(parse_youtube_id(url), url)

	# -- KB Video doctype ----------------------------------------------------------

	def test_video_derives_id_and_thumbnail_and_published_date(self):
		doc = frappe.get_doc(
			{
				"doctype": "KB Video",
				"title": f"{TAG} v",
				"youtube_url": "https://youtu.be/dQw4w9WgXcQ",
				"category": _category_id(),
				"status": "Published",
			}
		).insert()
		self.assertEqual(doc.youtube_id, "dQw4w9WgXcQ")
		self.assertEqual(doc.thumbnail, "https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg")
		self.assertEqual(str(doc.published_on), today())

	def test_video_keeps_a_custom_thumbnail(self):
		doc = frappe.get_doc(
			{
				"doctype": "KB Video",
				"title": f"{TAG} v",
				"youtube_url": "https://youtu.be/dQw4w9WgXcQ",
				"thumbnail": "https://cdn.example/t.jpg",
				"category": _category_id(),
			}
		).insert()
		self.assertEqual(doc.thumbnail, "https://cdn.example/t.jpg")

	def test_video_with_bad_url_is_rejected(self):
		doc = frappe.get_doc(
			{
				"doctype": "KB Video",
				"title": f"{TAG} v",
				"youtube_url": "nope",
				"category": _category_id(),
			}
		)
		self.assertRaises(frappe.ValidationError, doc.insert)

	# -- KB Article doctype --------------------------------------------------------

	def _article_doc(self, **kw):
		doc = frappe.get_doc(
			{
				"doctype": "KB Article",
				"title": f"{TAG} a",
				"summary": "s",
				"category": _category_id(),
				"languages": [EN],
				**kw,
			}
		)
		return doc

	def test_article_needs_a_language_version(self):
		doc = self._article_doc(languages=[])
		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_article_rejects_duplicate_language(self):
		doc = self._article_doc(languages=[EN, dict(EN)])
		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_article_audience_scope_must_match_level(self):
		self.assertRaises(
			frappe.LinkValidationError,
			self._article_doc(audience_scopes=[{"region": "ET04-W01"}]).insert,  # a Woreda is not a DA Region
		)
		self.assertRaises(frappe.ValidationError, self._article_doc(audience_scopes=[{}]).insert)  # empty row

	def test_article_audience_scope_must_follow_the_hierarchy(self):
		for bad in (
			{"zone": "ET04-Z01"},  # a Zone needs its Region
			{"region": "ET04", "woreda": "ET04-W01"},  # a Woreda needs its Zone
			{"region": "ET03", "zone": "ET04-Z01"},  # the Zone is in ET04
			{"region": "ET04", "zone": "ET04-Z02", "woreda": "ET04-W01"},  # the Woreda is in ET04-Z01
		):
			with self.subTest(bad=bad):
				self.assertRaises(frappe.ValidationError, self._article_doc(audience_scopes=[bad]).insert)
		for good in ({"region": "ET04"}, {"region": "ET04", "zone": "ET04-Z01"}, W01_PATH):
			with self.subTest(good=good):
				self._article_doc(audience_scopes=[good]).insert()

	def test_article_sets_published_date_when_published(self):
		doc = self._article_doc(status="Published").insert()
		self.assertEqual(str(doc.published_on), today())

	def test_send_log_drives_send_count_and_blocks_deletes(self):
		art = self._article_doc().insert()
		self.assertEqual(art.send_count, 0)
		for who in ("0911000001", "0911000002"):
			frappe.get_doc(
				{"doctype": "KB Send Log", "article": art.name, "recipient": who, "channel": "SMS"}
			).insert()
		self.assertEqual(frappe.db.get_value("KB Article", art.name, "send_count"), 2)
		log = frappe.get_all("KB Send Log", filters={"article": art.name}, limit=1, pluck="name")[0]
		self.assertRaises(frappe.ValidationError, frappe.delete_doc, "KB Send Log", log)
		self.assertRaises(frappe.ValidationError, frappe.delete_doc, "KB Article", art.name)

	# -- API: writers --------------------------------------------------------------

	def test_writer_creates_updates_and_reads_an_article(self):
		frappe.set_user(WRITER)
		res = _article(languages=[EN, AM], status="Draft")
		self.assertEqual(_code(res), "ok")
		name = res["data"]["name"]
		self.assertEqual([r["language"] for r in res["data"]["languages"]], ["EN", "አማ"])

		upd = article_api.update_article(name, summary="changed", status="Published")
		self.assertEqual((upd["data"]["summary"], upd["data"]["status"]), ("changed", "Published"))
		self.assertEqual(len(upd["data"]["languages"]), 2)  # untouched table is kept

		upd = article_api.update_article(name, languages=[AM])
		self.assertEqual([r["language"] for r in upd["data"]["languages"]], ["አማ"])  # table replaced

		self.assertEqual(article_api.get_article(name)["data"]["name"], name)

	def test_article_send_count_cannot_be_set_through_the_api(self):
		frappe.set_user(WRITER)
		res = _article(send_count=99)
		self.assertEqual(res["data"]["send_count"], 0)

	def test_article_create_validation_errors_use_the_error_envelope(self):
		frappe.set_user(WRITER)
		self.assertEqual(
			_code(article_api.create_article(title="x", summary="s", category=_category_id())),
			"VALIDATION_ERROR",
		)
		self.assertEqual(_code(_article(audience_scopes=[{"region": "ET04-W01"}])), "VALIDATION_ERROR")

	def test_writer_creates_and_updates_a_video(self):
		frappe.set_user(WRITER)
		res = _video(status="Published", audience_scopes=[{"region": "ET04"}])
		self.assertEqual(_code(res), "ok")
		self.assertEqual(res["data"]["youtube_id"], "dQw4w9WgXcQ")
		upd = video_api.update_video(res["data"]["name"], youtube_url="https://youtu.be/9bZkp7q19f0")
		self.assertEqual(upd["data"]["youtube_id"], "9bZkp7q19f0")

	def test_list_and_get_show_who_created_and_last_changed_an_item(self):
		frappe.set_user(WRITER)
		article = _article(status="Published", audience_scopes=[{"region": "ET04"}])["data"]["name"]
		video = _video(status="Published", audience_scopes=[{"region": "ET04"}])["data"]["name"]
		frappe.set_user(SUPERVISOR)
		article_api.update_article(article, summary="changed")
		video_api.update_video(video, description="changed")

		names = {u: frappe.db.get_value("User", u, "full_name") for u in (WRITER, SUPERVISOR)}
		for api, list_items, get_item, name in (
			(article_api, article_api.list_articles, article_api.get_article, article),
			(video_api, video_api.list_videos, video_api.get_video, video),
		):
			doc = frappe.get_doc(api.DOCTYPE, name)
			listed = next(r for r in list_items(search=TAG, limit=100)["data"] if r["name"] == name)
			for item in (listed, get_item(name)["data"]):
				self.assertEqual(
					(
						item["owner"],
						item["owner_full_name"],
						item["modified_by"],
						item["modified_by_full_name"],
					),
					(WRITER, names[WRITER], SUPERVISOR, names[SUPERVISOR]),
					api.DOCTYPE,
				)
				self.assertEqual((item["creation"], item["modified"]), (doc.creation, doc.modified))

	def test_video_bad_url_is_a_validation_error(self):
		frappe.set_user(WRITER)
		self.assertEqual(_code(_video(youtube_url="nope")), "VALIDATION_ERROR")

	def test_supervisor_and_executive_can_create_and_update(self):
		for user in (SUPERVISOR, EXECUTIVE):
			frappe.set_user(user)
			art = _article(status="Draft")
			self.assertEqual(_code(art), "ok", user)
			upd = article_api.update_article(art["data"]["name"], status="Published")
			self.assertEqual(_code(upd), "ok", user)
			vid = _video()
			self.assertEqual(_code(vid), "ok", user)
			upd = video_api.update_video(vid["data"]["name"], title=f"{TAG} renamed")
			self.assertEqual(_code(upd), "ok", user)

	def test_writers_see_draft_and_archived_items_of_their_permitted_users_only(self):
		from frappe.permissions import add_user_permission

		created = {}
		for user, status in (
			(WRITER, "Draft"),
			(EXECUTIVE, "Draft"),
			(SUPERVISOR, "Draft"),
			(WRITER, "Archived"),
		):
			frappe.set_user(user)
			for kind, make in (("article", _article), ("video", _video)):
				created[(kind, user, status)] = make(title=f"{TAG} {user} {status}", status=status)["data"][
					"name"
				]
		frappe.set_user(WRITER)
		published = {
			"article": _article(status="Published")["data"]["name"],
			"video": _video(status="Published")["data"]["name"],
		}

		# The Supervisor's team: themselves and the Executive (as DA Hierarchy User Permissions give)
		frappe.set_user("Administrator")
		for allowed in (SUPERVISOR, EXECUTIVE):
			add_user_permission("User", allowed, SUPERVISOR, ignore_permissions=True)
		_commit()

		for kind, list_items, get_item in (
			("article", article_api.list_articles, article_api.get_article),
			("video", video_api.list_videos, video_api.get_video),
		):
			mine = {created[(kind, EXECUTIVE, "Draft")], created[(kind, SUPERVISOR, "Draft")]}
			others = {created[(kind, WRITER, "Draft")], created[(kind, WRITER, "Archived")]}

			frappe.set_user(SUPERVISOR)
			names = {r["name"] for r in list_items(search=TAG, limit=100)["data"]}
			self.assertEqual(names & (mine | others), mine, kind)
			self.assertIn(published[kind], names, kind)  # Published is not limited by owner
			drafts = {r["name"] for r in list_items(search=TAG, status="Draft", limit=100)["data"]}
			self.assertEqual(drafts, mine, kind)
			self.assertEqual(list_items(search=TAG, status="Archived", limit=100)["meta"]["total"], 0, kind)
			for name in mine | {published[kind]}:
				self.assertEqual(_code(get_item(name)), "ok", (kind, name))
			for name in others:
				self.assertEqual(_code(get_item(name)), "NOT_FOUND", (kind, name))

			# No User Permission on User: not limited, as in Frappe
			frappe.set_user(WRITER)
			names = {r["name"] for r in list_items(search=TAG, limit=100)["data"]}
			self.assertTrue((mine | others | {published[kind]}) <= names, kind)

		# Editing goes through the same check: another team's draft is not found
		frappe.set_user(SUPERVISOR)
		upd = article_api.update_article(created[("article", WRITER, "Draft")], summary="x")
		self.assertEqual(_code(upd), "NOT_FOUND")

	def test_published_list_says_who_may_archive_each_item(self):
		from frappe.permissions import add_user_permission

		created = {}
		for user in (WRITER, EXECUTIVE, SUPERVISOR):
			frappe.set_user(user)
			for kind, make in (("article", _article), ("video", _video)):
				created[(kind, user)] = make(title=f"{TAG} {user} pub", status="Published")["data"]["name"]
		frappe.set_user("Administrator")
		for allowed in (SUPERVISOR, EXECUTIVE):  # the Supervisor's team
			add_user_permission("User", allowed, SUPERVISOR, ignore_permissions=True)
		_commit()

		for kind, list_items in (("article", article_api.list_articles), ("video", video_api.list_videos)):
			ours = {created[(kind, u)]: u for u in (WRITER, EXECUTIVE, SUPERVISOR)}

			def flags(user, kind=kind, list_items=list_items, ours=ours, **query):
				frappe.set_user(user)
				rows = list_items(search=TAG, limit=100, **query)["data"]
				return {r["name"]: r.get("can_archive") for r in rows if r["name"] in ours}

			# Supervisor: their own and their team's items, not another writer's
			self.assertEqual(
				flags(SUPERVISOR, status="Published"),
				{
					created[(kind, WRITER)]: False,
					created[(kind, EXECUTIVE)]: True,
					created[(kind, SUPERVISOR)]: True,
				},
				kind,
			)
			# A writer with no User Permission on User may archive every item
			self.assertEqual(set(flags(WRITER, status="Published").values()), {True}, kind)
			# A reader may archive nothing
			reader = flags(READER_W01, status="Published")
			self.assertTrue(reader, kind)
			self.assertEqual(set(reader.values()), {False}, kind)
			# Without status=Published the flag is not sent
			self.assertEqual(set(flags(SUPERVISOR).values()), {None}, kind)

	def test_unknown_item_is_not_found(self):
		frappe.set_user(WRITER)
		self.assertEqual(_code(article_api.get_article("KB-ART-NOPE")), "NOT_FOUND")
		self.assertEqual(_code(video_api.update_video("KB-VID-NOPE", title="x")), "NOT_FOUND")

	# -- API: access control -------------------------------------------------------

	def test_only_writer_roles_can_create_or_update(self):
		frappe.set_user(WRITER)
		name = _article(status="Published")["data"]["name"]
		for user in (READER_W01, COMMS):
			frappe.set_user(user)
			self.assertEqual(_code(_article()), "PERMISSION_DENIED", user)
			self.assertEqual(_code(_video()), "PERMISSION_DENIED", user)
			self.assertEqual(_code(article_api.update_article(name, summary="x")), "PERMISSION_DENIED", user)
		frappe.set_user("Guest")
		self.assertEqual(_code(article_api.list_articles()), "PERMISSION_DENIED")

	def test_reader_sees_only_published_items(self):
		frappe.set_user(WRITER)
		_article(title=f"{TAG} draft", status="Draft")
		_article(title=f"{TAG} live", status="Published")
		_article(title=f"{TAG} old", status="Archived")
		draft = frappe.db.get_value("KB Article", {"title": f"{TAG} draft"}, "name")
		_commit()
		frappe.set_user(READER_W01)
		titles = {r["title"] for r in article_api.list_articles()["data"] if r["title"].startswith(TAG)}
		self.assertEqual(titles, {f"{TAG} live"})
		self.assertEqual(_code(article_api.get_article(draft)), "NOT_FOUND")
		frappe.set_user(WRITER)  # writers see every status and can filter
		titles = {r["title"] for r in article_api.list_articles(status="Archived")["data"]}
		self.assertIn(f"{TAG} old", titles)
		self.assertEqual(_code(article_api.list_articles(status="Bogus")), "VALIDATION_ERROR")

	def test_audience_scope_limits_who_can_read(self):
		frappe.set_user(WRITER)
		everyone = _article(title=f"{TAG} everyone", status="Published")["data"]["name"]
		woreda = _article(title=f"{TAG} woreda", status="Published", audience_scopes=[W01_PATH])["data"][
			"name"
		]
		region = _article(title=f"{TAG} region", status="Published", audience_scopes=[{"region": "ET04"}])[
			"data"
		]["name"]
		_commit()

		def visible(user):
			frappe.set_user(user)
			return {
				r["title"].removeprefix(f"{TAG} ")
				for r in article_api.list_articles()["data"]
				if r["title"].startswith(TAG)
			}

		self.assertEqual(visible(READER_W01), {"everyone", "woreda", "region"})
		self.assertEqual(visible(READER_W02), {"everyone"})  # another Region and Woreda
		self.assertEqual(visible(COMMS), {"everyone"})  # read-only role with no area grant
		self.assertEqual(visible(EXECUTIVE), {"everyone", "woreda", "region"})  # writers see every audience
		frappe.set_user(READER_W02)
		self.assertEqual(_code(article_api.get_article(everyone)), "ok")
		self.assertEqual(_code(article_api.get_article(woreda)), "NOT_FOUND")  # hidden, not forbidden
		_commit()
		self.assertEqual(_code(article_api.get_article(region)), "NOT_FOUND")

	def test_video_audience_is_enforced_too(self):
		frappe.set_user(WRITER)
		vid = _video(status="Published", audience_scopes=[W01_PATH])["data"]["name"]
		frappe.set_user(READER_W01)
		self.assertEqual(_code(video_api.get_video(vid)), "ok")
		frappe.set_user(READER_W02)
		self.assertEqual(_code(video_api.get_video(vid)), "NOT_FOUND")
		self.assertNotIn(vid, [r["name"] for r in video_api.list_videos()["data"]])

	def test_narrowest_grant_wins_when_reaching_areas(self):
		with as_user(READER_W01):
			woreda_user = common._reach()
		self.assertIn("ET04-W01", woreda_user)
		self.assertIn("ET04-Z01", woreda_user)  # ancestor: content aimed at the Zone reaches the Woreda
		self.assertIn("ET04", woreda_user)
		self.assertIn("ET04-W01-K01", woreda_user)  # descendant: the Woreda's Kebeles
		self.assertNotIn("ET04-W09", woreda_user)  # the Region on the assignment is not a Region grant
		self.assertNotIn("ET04-Z02", woreda_user)
		with as_user(EXECUTIVE):
			region_user = common._reach()
		self.assertTrue(
			{"ET04", "ET04-Z01", "ET04-W01", "ET04-Z02", "ET04-W09", "ET04-W01-K01"} <= region_user
		)
		self.assertNotIn("ET03", region_user)

	# -- API: list behaviour -------------------------------------------------------

	def test_list_filters_search_language_and_paging(self):
		frappe.set_user(WRITER)
		for i in range(3):
			_article(title=f"{TAG} teff {i}", status="Published", languages=[EN])
		_article(title=f"{TAG} maize", status="Published", languages=[EN, AM])

		cat = _category_id()
		res = article_api.list_articles(category=cat, search=f"{TAG} teff")
		self.assertEqual(res["meta"]["total"], 3)
		res = article_api.list_articles(category=cat, language="አማ")
		self.assertEqual([r["title"] for r in res["data"]], ["am title"])  # language wording, not the default
		res = article_api.list_articles(category=cat, limit=2, start=2)
		self.assertEqual((res["meta"]["count"], res["meta"]["total"], res["meta"]["start"]), (2, 4, 2))
		self.assertEqual(_code(article_api.list_articles(limit="abc")), "VALIDATION_ERROR")

	def test_list_page_size_is_capped(self):
		frappe.set_user(WRITER)
		self.assertEqual(article_api.list_articles(limit=5000)["meta"]["limit"], common.MAX_PAGE_LENGTH)
		self.assertEqual(article_api.list_articles(limit=0)["meta"]["limit"], 1)

	def test_article_list_reports_available_languages(self):
		frappe.set_user(WRITER)
		_article(title=f"{TAG} both", status="Published", languages=[EN, AM])
		row = next(
			r
			for r in article_api.list_articles(category=_category_id())["data"]
			if r["title"] == f"{TAG} both"
		)
		self.assertEqual(row["languages"], ["EN", "አማ"])

	# -- API: categories -----------------------------------------------------------

	def test_categories_list_filters_enabled_and_sort_order(self):
		frappe.set_user("Administrator")
		cat_id = _category_id()
		frappe.db.set_value("KB Category", cat_id, "sort_order", -1)  # sorts first
		_commit()
		for user in (READER_W01, COMMS, WRITER):
			frappe.set_user(user)
			enabled_only = category_api.list_categories(enabled=1)
			self.assertEqual(_code(enabled_only), "ok", user)
			ids = [r["category_id"] for r in enabled_only["data"]]
			labels = [r["category_name"] for r in enabled_only["data"]]
			self.assertEqual(ids[0], cat_id, user)
			self.assertEqual(labels[0], CATEGORY, user)
			self.assertNotIn(CATEGORY_OFF, labels, user)
			self.assertEqual(enabled_only["meta"]["count"], len(ids))

			disabled_only = category_api.list_categories(enabled=0)
			self.assertIn(CATEGORY_OFF, [r["category_name"] for r in disabled_only["data"]], user)
			self.assertNotIn(CATEGORY, [r["category_name"] for r in disabled_only["data"]], user)

			all_rows = category_api.list_categories()
			names = {r["category_name"] for r in all_rows["data"]}
			self.assertTrue({CATEGORY, CATEGORY_OFF} <= names, user)
		self.assertEqual(
			set(enabled_only["data"][0]),
			{"category_id", "category_name", "category_name_am", "color", "sort_order", "enabled"},
		)

	def test_categories_list_needs_a_kb_role(self):
		frappe.set_user("Guest")
		self.assertEqual(_code(category_api.list_categories()), "PERMISSION_DENIED")

	def test_writer_creates_and_updates_a_category(self):
		frappe.set_user(WRITER)
		label = f"{TAG} New Cat"
		res = category_api.create_category(
			category_name=label,
			category_name_am="አዲስ",
			color="#112233",
			sort_order=5,
			enabled=1,
		)
		self.assertEqual(_code(res), "ok")
		cat_id = res["data"]["category_id"]
		self.assertTrue(cat_id.startswith("KB-CAT-"))
		self.assertEqual(res["data"]["category_name"], label)
		self.assertEqual(
			set(res["data"]),
			{"category_id", "category_name", "category_name_am", "color", "sort_order", "enabled"},
		)

		upd = category_api.update_category(
			cat_id, category_name=f"{label} Renamed", color="#445566", sort_order=2
		)
		self.assertEqual(_code(upd), "ok")
		self.assertEqual(upd["data"]["category_id"], cat_id)  # id stable when label changes
		self.assertEqual(upd["data"]["category_name"], f"{label} Renamed")
		self.assertEqual(upd["data"]["color"], "#445566")
		self.assertEqual(upd["data"]["sort_order"], 2)

	def test_category_create_requires_category_name(self):
		frappe.set_user(WRITER)
		self.assertEqual(_code(category_api.create_category(color="#000000")), "VALIDATION_ERROR")

	def test_category_name_must_be_unique(self):
		frappe.set_user(WRITER)
		self.assertEqual(_code(category_api.create_category(category_name=CATEGORY)), "VALIDATION_ERROR")

	def test_category_update_unknown_is_not_found(self):
		frappe.set_user(WRITER)
		self.assertEqual(_code(category_api.update_category("KB-CAT-NOPE", category_name="x")), "NOT_FOUND")

	def test_only_category_writers_can_create_or_update(self):
		frappe.set_user(WRITER)
		cat_id = _category_id()
		# DA / Supervisor / Executive: read-only on KB Category DocPerm
		for user in (READER_W01, SUPERVISOR, EXECUTIVE):
			frappe.set_user(user)
			self.assertEqual(
				_code(category_api.create_category(category_name=f"{TAG} denied {user}")),
				"PERMISSION_DENIED",
				user,
			)
			self.assertEqual(
				_code(category_api.update_category(cat_id, sort_order=9)),
				"PERMISSION_DENIED",
				user,
			)
		# Communications Officer has write on KB Category
		frappe.set_user(COMMS)
		res = category_api.create_category(category_name=f"{TAG} Comms Cat")
		self.assertEqual(_code(res), "ok")
		self.assertEqual(_code(category_api.update_category(res["data"]["category_id"], sort_order=3)), "ok")
		frappe.set_user("Guest")
		self.assertEqual(
			_code(category_api.create_category(category_name=f"{TAG} guest")), "PERMISSION_DENIED"
		)
