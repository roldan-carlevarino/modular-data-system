# Notes API Contract

## Authentication and ownership

All notes routes require `Authorization: Bearer <access_token>`. The API uses
the existing JWT dependency: the validated token's `sub` is the note owner. The
client must not send an owner/user ID. The fixed profiles are categories within
that owner, not roles or authorization identities. Every read, update, and
delete scopes by both JWT owner and profile; a note outside either scope returns
the same `404 Note not found` response.

The existing `demo` JWT is shared and read-only. The normal account is
configured with `AUTH_USERNAME` and `AUTH_PASSWORD_HASH`; this repository does
not provide public signup or a multi-account user directory. The storage/API
model supports isolation between different JWT subjects, but creating and
provisioning more users remains outside this notes feature.

## Routes

The FastAPI app does not have a global `/api` prefix. The effective paths are
listed below; if the deployment exposes the service behind an `/api` proxy, the
frontend can prepend that deployment prefix without changing the backend path.

| Method | Path | Result |
| --- | --- | --- |
| `GET` | `/profiles/{profile}/notes?q={query}` | List notes; optional case-insensitive substring search across title and body |
| `GET` | `/profiles/{profile}/notes/{id}` | Get one note |
| `POST` | `/profiles/{profile}/notes` | Create a note |
| `PATCH` | `/profiles/{profile}/notes/{id}` | Update only supplied editable fields |
| `DELETE` | `/profiles/{profile}/notes/{id}` | Delete a note; returns `{"ok": true}` |

Allowed `profile` values are `Keysight`, `Study`, and `Personal Projects`.
Allowed colors are `yellow`, `pink`, `blue`, `green`, and `gray`.

## JSON model

```json
{
  "id": "d6a36e94-7cd8-483d-9cb0-df057ef701f2",
  "title": "Read chapter 4",
  "body": "Review the examples",
  "color": "yellow",
  "created": 1791115200123,
  "updated": 1791115200123
}
```

`created` and `updated` are Unix epoch milliseconds (JSON integers). The server
generates UUID string IDs and both timestamps. A new note defaults to empty
`title`/`body` and `yellow`. On update, `created` is immutable and `updated`
advances monotonically. A PATCH changes only the supplied fields; distinct
field updates from separate windows therefore do not overwrite one another.

## Examples

Create an empty note:

```http
POST /profiles/Keysight/notes
Authorization: Bearer <access_token>
Content-Type: application/json

{}
```

Response `200`:

```json
{
  "id": "d6a36e94-7cd8-483d-9cb0-df057ef701f2",
  "title": "",
  "body": "",
  "color": "yellow",
  "created": 1791115200123,
  "updated": 1791115200123
}
```

For migration, create with note content and color:

```http
POST /profiles/Study/notes
Authorization: Bearer <access_token>
Content-Type: application/json

{"title":"Linear algebra","body":"Eigenvalues recap","color":"blue"}
```

Partial autosave:

```http
PATCH /profiles/Study/notes/d6a36e94-7cd8-483d-9cb0-df057ef701f2
Authorization: Bearer <access_token>
Content-Type: application/json

{"body":"Updated recap"}
```

The response to POST/PATCH/GET-by-ID is the complete note object. List returns
an array of note objects ordered by `created` descending (ID descending breaks
timestamp ties). Example search:

```http
GET /profiles/Study/notes?q=eIgEn
Authorization: Bearer <access_token>
```

The UI can group by local creation date with `new Date(note.created)` and show
the edit date from `note.updated`. The API returns all timestamps in
milliseconds, independent of the browser timezone.

## Errors

Errors use the FastAPI/repo shape `{"detail":"..."}`.

| Status | Meaning |
| --- | --- |
| `400` | Unsupported profile, invalid color/value, unknown field, or empty PATCH |
| `401` | Missing, invalid, or expired bearer token |
| `403` | Attempted write with the shared read-only demo token |
| `404` | Note does not exist in the requested profile/owner scope |
| `422` | Request body is not a JSON object / cannot be parsed as the route payload |
| `500` | Database or server error |

Example not found (also used for IDs belonging to another profile or JWT
subject):

```json
{"detail":"Note not found"}
```

## Frontend migration from localStorage

The browser currently stores `notes_app_v1::<perfil>` and
`notes_active_profile`. There was also a legacy migration from `notes_app` to
`notes_app_v1::Keysight`. Before moving data, the frontend should run/preserve
that legacy migration so those old notes are included under `Keysight`.

Recommended one-time migration:

1. Keep the existing localStorage keys unchanged as a backup. Read and parse
   all three profile keys after the legacy `notes_app` migration has run.
2. Authenticate using the existing `/auth/login` flow and use its bearer token;
   do not send a user ID. The demo account cannot create notes.
3. For each local note, POST `title`, `body`, and a valid `color` to its matching
   profile route. Store the returned server ID alongside the local ID in a
   migration manifest, and refresh the local list from the API only after the
   profile's uploads have been confirmed.
4. Keep the old keys and manifest until all profiles have been fetched back and
   compared with the source data. Remove local copies only after explicit
   verification/backup; refresh other open windows after a successful API
   mutation.

There is intentionally no bulk-import endpoint: this repository has no import
route convention, and normal authenticated CRUD provides the constrained write
path without trusting client-supplied ownership, IDs, or timestamps. As a
result, migration preserves note content and color, but API-generated IDs and
timestamps are new; historical IDs/creation/edit times remain in the retained
local backup and are not represented by the CRUD API. If preserving those
historical metadata on the server is a hard requirement, it needs a separately
reviewed, authenticated, idempotent migration contract before local data is
removed.

The API does not broadcast window changes. After a successful POST/PATCH/DELETE,
the frontend should use its existing cross-window refresh/notification method
or refetch the affected profile.