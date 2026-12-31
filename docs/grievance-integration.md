# Grievance integration

DA Services does not store grievance cases. The caller authenticates with DA Services. DA Services forwards that same FE `Authorization` bearer to the Grievance Service. There is no separate service-account login.

The live HTTP client always runs. Configure **Grievance Base URL** on DA Services Settings. The call table and field mapping are in [grievance-da-http.md](grievance-da-http.md). This page is the path those calls take.

Officer actions (resolve, reopen, close, reassign) are not on the DA routes.

## Flow

```mermaid
sequenceDiagram
  actor Agent
  participant DA as DA Services
  participant Client as Grievance client
  participant GS as Grievance Service

  Agent->>DA: /api/v1/da-services/grievances, FE bearer
  Note over DA: No DA role/scope gate; Frappe login only
  Note over Client,GS: Forward FE Authorization bearer to gateway /v1/...
  alt Submit
    Client->>GS: POST /v1/grievances (JSON or multipart with files; farmer_id when raised for a farmer)
  else Read one ticket
    Client->>GS: GET /v1/grievances/{ticket}/timeline
  else List or summary
    Client->>GS: GET /v1/grievances (optional farmer_id filter) or /summary
  else Form options
    Client->>GS: GET /v1/submitters/options, no bearer
    Client->>GS: GET /v1/grievances/options
  else Farmer documents (profile Documents tab)
    Client->>GS: GET /v1/farmers/{farmer_id}/documents
    Client->>GS: GET /v1/attachments/{attachment_id}/view (after membership check)
  end
  DA-->>Agent: DA envelope with the upstream data as sent
```

Success responses are the Grievance Service's `data` payload as it arrives, inside the DA success envelope — DA Services does not rename or drop fields (STG-530: `farmer_id` on submit/list, `submitter.farmer_id` on the case, and the farmer documents list all reach the FE untouched). The one exception is a repeated `client_submission_uuid`, where upstream answers with an error body naming the original ticket and DA Services returns `{"ticket_number": …}`, with its existing attachments when the repeated submit carried files.

A voice create may send `skip_duplicate_check=1` with an audio attachment; DA Services forwards the flag to the Grievance Service, which owns duplicate detection.

A failed live submit returns HTTP 503. Offline queue / `POST /grievances/sync/retry` is not finalized yet.

Creating with evidence (multipart `files` / `file`) requires `client_op_id`, and the caller must reuse the same value on a retry; plain JSON creates may omit it and get a generated UUID. Create and post-create upload requests are bounded locally by **Grievance Max Files Per Request** and **Grievance Max File Size (MB)** on DA Services Settings (both default 10); over-limit requests get `400` before anything is sent upstream.
