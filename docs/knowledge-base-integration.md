# Knowledge Base integration

KB content (articles, videos) and topic categories for the DA Services Knowledge Base screen.

Prefix: `/api/v1/da-services`. Envelope: `success_response`. Postman: `postman/DA-Services/`.

## KB Category

DocType `KB Category`. Autoname `KB-CAT-{#####}`. Document `name` is exposed to the FE as **`category_id`**. `category_name` is the unique display label (`reqd` + `unique` in meta).

| What FE sees | Meaning | Example |
| --- | --- | --- |
| `category_id` | Auto-generated primary key (stable) | `KB-CAT-00001` |
| `category_name` | Human label (unique, editable) | `Crop production` |

Rules:

1. Server assigns `category_id` on create. Clients do not send it on create.
2. List / create / update responses include `category_id`.
3. Update is keyed by path `category_id`.
4. Changing `category_name` does not change `category_id`.
5. Article / Video `category` Link stores `category_id` (document name), not the label.

### Routes

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/knowledge-base/categories` | Optional query `enabled=0\|1`. Omit to return all. Ordered by `sort_order`, then `category_name`. |
| POST | `/knowledge-base/categories` | 201. Body requires `category_name`. Optional: `category_name_am`, `color`, `sort_order`, `enabled`. |
| PATCH | `/knowledge-base/categories/<category_id>` | Partial update. All body fields optional. |

### Permissions (DocPerm)

| Role | create / write | read |
| --- | --- | --- |
| System Manager, OAN Administrator, Communications Officer | yes | yes |
| Development Agent, Supervisor, Executive | no | yes |

### Response shape

```json
{
  "category_id": "KB-CAT-00001",
  "category_name": "Crop production",
  "category_name_am": "...",
  "color": "#4CAF50",
  "sort_order": 0,
  "enabled": 1
}
```

List / create / update include `enabled`. Filter list with query `enabled=0` or `enabled=1`.

Existing rows created before autoname change keep their prior document names; GET still returns those as `category_id`. New creates use `KB-CAT-#####`.

## Articles and videos

| Resource | List / get / create / update |
| --- | --- |
| Articles | `/knowledge-base/articles`, `/knowledge-base/articles/<article_id>` |
| Videos | `/knowledge-base/videos`, `/knowledge-base/videos/<video_id>` |

Create/update require write on the content DocType (Admin / Supervisor / Executive / System Manager). Communications Officer is read-only on articles and videos. Pass `category` as a **`category_id`** Link value.

Who sees which status:

| Caller | Published | Draft / Archived |
| --- | --- | --- |
| Reader (no write on the DocType) | only items whose audience covers them | never |
| Writer | every item | only items whose `owner` the writer's User Permissions on `User` allow: their own and their DA Hierarchy team's (`services/hierarchy_user_permissions.py`) |
| Writer with no User Permission on `User`, or Administrator | every item | every item (no limit, as in Frappe) |

This applies to the lists (`status` only narrows them further), to `GET` by id (an item the caller may not see
is 404) and to `PATCH`, which loads the item the same way.

With `status=Published`, every row of `GET /knowledge-base/articles` and `GET /knowledge-base/videos` also has
`can_archive` (boolean): `true` when the caller is a writer and the item's `owner` is one their User Permissions on
`User` allow (themselves and their DA Hierarchy team; every owner for a writer with no User Permission on `User`,
and for Administrator). A reader always gets `false`. Without `status=Published` the field is not sent. It is a
hint for the UI: `PATCH` itself does not check it.

Every article and video in `GET` (list and by id), and in the create / update responses, also says who created
it and who last changed it, and when:

| Field | Value |
| --- | --- |
| `owner` | User who created it |
| `owner_full_name` | that User's full name (`null` when the User has none) |
| `creation` | when it was created |
| `modified` | when it was last changed |
| `modified_by` | User who last changed it |
| `modified_by_full_name` | that User's full name (`null` when the User has none) |

The full names come from one `User` query per response (`services/utils.user_full_names`).

## Send to farmers

`POST /knowledge-base/articles/<article_id>/send-to-farmers`: the "Send to Farmers" modal.

```json
{
  "message": "Daily update on weather",
  "language": "EN",
  "channels": ["sms", "telegram"],
  "region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": null
}
```

201 → `{"data": {"send_request_id": "KB-REQ-2026-0000001", "article", "language", "channels", "region", "zone", "woreda", "kebele", "delivery_status": "Queued"}}`.

| Rule | Error |
| --- | --- |
| Caller needs create on **KB Send Request** (System Manager, OAN Administrator, Communications Officer, Supervisor, Executive, Development Agent) and must see the article | 403 / 404 |
| Article must be `Published` | 400 |
| `message` required and must fit one SMS part: 160 GSM-7 characters, or 70 when it has Amharic text (OAN Messaging sends nothing longer) | 400 |
| `channels`: non-empty list of `sms`, `telegram`; must include `sms`. `telegram` is stored but not sent (no farmer has a Telegram chat id yet) | 400 |
| `language`: one of the article's versions (`EN`, `አማ`); default the first | 400 |
| Area: the lowest code sent is the area; levels above are optional and must be its parents; an unknown code is 400. Outside the caller's User Permissions, or no area for a caller limited to some areas | 400 / 403 |

Nothing is sent inside the request. The flow (`services/kb_send_delivery.py`, same design as farmer broadcasts):

1. **KB Send Request** is saved (article, message, language, `sms` / `telegram`, Region / Zone / Woreda / Kebele) and recorded as the `knowledge_base.article.sent` audit event. Its `after_insert` queues job 1.
2. **Job 1 `build_farmer_logs`** runs as the sender: pages through the `GET /farmers` search (Master Data Sync account) for the area within the sender's User Permissions, and writes one **KB Send Log** row per farmer: `send_request`, `farmer_id`, `reg_id`, `farmer_name`, `phone`, area Links, `status` = `Queued` (has a phone) or `Not sent`. Then it recounts `KB Article.send_count` and sets `recipients`, `logs_ready`.
3. **Job 2 `queue_farmer_sms`** queues one SMS per `Queued` row with a phone (`queue_sms`, purpose `broadcast`, in the chosen language) and keeps the OAN Message on the row; when OAN Messaging queues nothing, the row is `Not sent`.
4. **Every 5 minutes** `sync_sms_status` copies the OAN Message state (`Sent` / `Delivered` / `Failed` / `Unknown`) to the row.

`delivery_status` goes `Queued` → `Sending` → `Completed`, or `Failed` (reason in the Error Log); an unfinished request is resumed hourly for 6 hours without a second row or SMS per farmer.

`send_count` = the KB Send Log rows of the article: every farmer it was sent to, over all requests.
