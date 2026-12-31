# Dashboard geography breakdown

`GET /api/v1/da-services/dashboard/geography-breakdown`

FE sends required `level=woreda|kebele` (fixed Admin / Supervisor screens). The API returns
**geo codes only**; the client resolves display names. Separate from Programme Health
(`GET /dashboard/summary`).

**Scope:** user-visible geography (DA Kebele / DA Woreda / DA Zone) and agents (DA Hierarchy)
use permission-aware `frappe.get_list` (DocPerm + User Permissions). Query filters only
**narrow** that set. Empty grant → empty rows. No role→view branching on this route.

## Query parameters

| Param | Notes |
| --- | --- |
| `level` | **Required.** `woreda` or `kebele`. Missing/invalid → ValidationError |
| `region`, `zone`, `woreda` | Exact geo codes; comma-separated or single. Narrows the visible set |
| `search` | `like` on primary codes (`name`/`zone` for woreda; `name`/`woreda` for kebele) — same filters as the page |
| `sort_by` | `name` (primary code) only |
| `sort_order` | `asc` / `desc` (default: asc) |
| `limit`, `start` | Pagination — FE page size (`limit` default **50**, `start` default **0** on the route) |

Primary list + `total` use one permission-aware `get_list` page and a COUNT with the **same**
filters (no second full materialization). Related farmer/kebele/agent counts are loaded only for
the current page’s codes. Agents reuse `list_hierarchy_da_geo`.

## Counts

| Column | Source |
| --- | --- |
| Farmers | `DA Kebele.farmer_count` via `get_list` (exclude Not Assigned). Woreda = sum of children. |
| Kebeles (`level=woreda` only) | Count of child `DA Kebele` rows from the same `get_list` |
| Agents | `DA Hierarchy` via same rules as `POST /da-agents` (`list_hierarchy_da_geo`), grouped by woreda or kebele |
| Grievances | `DA Kebele.grievance_count` via `get_list` (exclude Not Assigned). Standing total from daily charts sync (`grvByAdminLevel`). Woreda = sum of children. |

## Response shapes

Woreda (`level=woreda`):

```json
{
  "view": "woreda",
  "rows": [
    {
      "woreda": "ET04-W01",
      "zone": "ET04-Z01",
      "farmers": 200,
      "kebeles": 2,
      "agents": 3,
      "grievances": 8
    }
  ],
  "total": 1,
  "page": { "limit": 50, "start": 0 },
  "sort": { "by": "name", "order": "asc" }
}
```

Kebele (`level=kebele`):

```json
{
  "view": "kebele",
  "rows": [
    {
      "kebele": "ET04-W01-K03",
      "woreda": "ET04-W01",
      "farmers": 120,
      "agents": 1,
      "grievances": 5
    }
  ],
  "total": 1,
  "page": { "limit": 50, "start": 0 },
  "sort": { "by": "name", "order": "asc" }
}
```

Envelope: `success_response` (`data` = payload above). No `range` (dates not used).

## Postman

`postman/Dashboard/OAN-DA-Dashboard.postman_collection.json` folder
**3. Geography breakdown**.
