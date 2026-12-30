# The administration API (DIAAT-373 Phase 4 and 7, DIAAT-406)

The endpoints administrators use to give and take away roles, decide access requests, set feature flags and
edit jurisdictions, and the one a Judge uses to read the history of a recording. Every route is behind
`require_permission` (see [`authz-permissions.md`](authz-permissions.md) for the table and
[`authz-token-and-context.md`](authz-token-and-context.md) for the token), and every example below is real
output from `./run-local.sh` with the dev personas (`X-Dev-Persona`), ids shortened.

All under `/api`. Send `Authorization: Bearer <BenchNotes token>`. Errors are `{"detail": {"code", "message"}}`;
a request ID is added next to `detail`. Every change below is audited (`audit_log`): the actor, the jurisdiction
and role they acted in (`active_jurisdiction_id`, `active_role`), the target and the change.

```bash
tok() { curl -s -X POST localhost:8000/api/auth/session -H "X-Dev-Persona: $1" ${2:+-H "X-Requested-Context: $2"} | jq -r .token; }
JADMIN=$(tok jadmin-iac IAC:JurisdictionAdministrator)     # acting as the IAC's administrator
```

## Who may assign what (the rules, in `domain/user_admin.py`)

| Role to assign | Who | Refused with |
|---|---|---|
| `Judge`, `LegalTextManager` in J | a JurisdictionAdministrator acting in J (`users.manage`), from the Users screen | another jurisdiction: 403 `jurisdiction_not_in_scope`; anyone else (a JurisdictionSuperAdministrator included): 403 `assignment_not_allowed` / `permission_denied` |
| `JurisdictionAdministrator` in J | a JurisdictionSuperAdministrator (`jurisdiction_admin.assign`), in any J, from the Jurisdictions screen | a JurisdictionAdministrator, a SystemAdministrator: 403 `assignment_not_allowed` |
| `JurisdictionSuperAdministrator` (global, no jurisdiction) | a SystemAdministrator only (`jurisdiction_super_admin.assign`) | everyone else: 403 `assignment_not_allowed` |
| `SystemAdministrator` | nobody (it is not a stored role) | 403 `assignment_not_allowed` |
| a role **to themselves** (giving or removing) | by the rows above, as for anyone: a SystemAdministrator JurisdictionSuperAdministrator (how the first one is set up); a JurisdictionSuperAdministrator JurisdictionAdministrator in any jurisdiction (it may also remove its own JurisdictionAdministrator); a JurisdictionAdministrator Judge or LegalTextManager in its jurisdiction; a Judge or LegalTextManager nothing (they raise an access request) | a role the role they act in does not assign: 403 `assignment_not_allowed` |
| the role they are **acting in** (removing it from themselves) | nobody | 403 `assignment_not_allowed` |

The rule (DIAAT-406): each role gives exactly one level, to others or to itself: the SystemAdministrator JurisdictionSuperAdministrator, the
JurisdictionSuperAdministrator JurisdictionAdministrator, the JurisdictionAdministrator Judge and LegalTextManager. Nobody else gives a role, and nobody
takes away the role they are acting in. Judge and LegalTextManager are asked for by access request, which only a JurisdictionAdministrator decides.

A user can hold roles in one or more jurisdictions, in any combination. For example, Judge in IAC, Judge and LegalTextManager in Employment, and
JurisdictionAdministrator in a third jurisdiction, all at once. "One jurisdiction" only means each assignment names exactly one jurisdiction
(JurisdictionSuperAdministrator and SystemAdministrator are global). It never limits how many jurisdictions a person can be in. A
JurisdictionAdministrator sees and changes only the assignments in its own jurisdiction of a user who holds roles elsewhere, and anyone may request
access to another jurisdiction even if they hold roles.

Where a role is held: a JurisdictionAdministrator assignment (like Judge and LegalTextManager) names exactly one jurisdiction, never none and never
several (`"jurisdiction"` is one code; null is 400 `invalid_assignment`, a list 422). A JurisdictionSuperAdministrator assignment is global
(`"jurisdiction": null`; a code is 400 `invalid_assignment`). The database backs this with `ck_role_assignment_jurisdiction` (migration 0009).
One person may be JurisdictionAdministrator in several jurisdictions through separate assignments, one per jurisdiction: each is its own context
(the web app's header has a jurisdiction control and a role control), with that jurisdiction's scope only. A JurisdictionAdministrator holds Judge or LegalTextManager only if given them (no derived roles:
migration 0013 stored them for every administrator that had them derived, [`authz-token-and-context.md`](authz-token-and-context.md)). A JurisdictionSuperAdministrator is one context, for all jurisdictions. Neither administrator
role can be asked for in an access request (400 `role_not_requestable`): only Judge and LegalTextManager can.

Nothing is assigned into a **disabled** jurisdiction: 409 `jurisdiction_disabled` (also for a SystemAdministrator, and when approving a request for one
that was disabled after the request was made; rejecting still works). An email that matches **more than one** user row (two Entra accounts have signed in with
the same address) is not guessed: 409 `ambiguous_email`, choose the person from the user list and assign by `user_id`.

Removing follows the same rules. Nobody deactivates themselves (403 `cannot_deactivate_self`). A name that is not a
role at all is 400 `invalid_role`. Which of the three permissions the assignment routes accept is enough depends on the
role: the rules above decide per request. The roles a caller may assign are `GET /admin/roles`, and a test asserts
that exactly those are accepted.

## Roles

`GET /api/admin/roles` (`users.manage`, `jurisdiction_admin.assign` or `jurisdiction_super_admin.assign`): the roles the caller may
assign, to others or to themselves, never `SystemAdministrator`; `tester_roles`, those of them that can be put in a jurisdiction's
test group. One shape, pinned by a test.

```json
{"roles": ["Judge", "LegalTextManager"], "tester_roles": ["Judge", "LegalTextManager"]}
```

That is a JurisdictionAdministrator's. A JurisdictionSuperAdministrator gets `["JurisdictionAdministrator"]`; a SystemAdministrator
`["JurisdictionSuperAdministrator"]`, to others or to themselves.

## Users

`GET /api/admin/users?search=&jurisdiction=&role=&page=1&page_size=25` (`users.manage`, `jurisdiction_admin.assign` or `jurisdiction_super_admin.assign`).
Users who have signed in, ordered by email, then people added by email who have not (`pending: true`). `page_size` is 1 to 200.

* A **JurisdictionAdministrator** lists the users with a role in the jurisdiction it acts in, showing only their assignments there.
  A `search` of three or more characters, with no `jurisdiction=` and no `role=`, matches the email of **any user who has signed in**
  (so someone with no role, or a role elsewhere, can be found and added), again showing only the assignments in its jurisdiction.
  `jurisdiction=` for another jurisdiction is 403 `jurisdiction_not_in_scope`.
* A **JurisdictionSuperAdministrator** or **SystemAdministrator** reaches it only to find whom to appoint (DIAAT-406): it lists everyone, but shows
  only the assignments of the role it appoints (JurisdictionAdministrator; JurisdictionSuperAdministrator). `jurisdiction=` and `role=` narrow it to
  those holding a role there (`role=JurisdictionSuperAdministrator` with no jurisdiction lists the global holders); `role=` for a role it does not
  appoint is 403 `assignment_not_allowed`. A SystemAdministrator is never an assignment and so appears nowhere.
* The `id` of a `pending` row is its first assignment's id: not a user, so deactivating it is 404, and every `assignments[].id` works with `DELETE /admin/assignments/{id}`.

```bash
curl -s "localhost:8000/api/admin/users?search=walkthrough" -H "Authorization: Bearer $JADMIN"
```
```json
{"items": [{"id": "f2d5a92f-…", "email": "walkthrough.judge@localhost.test", "name": null, "is_active": true,
            "assignments": [{"id": "f2d5a92f-…", "jurisdiction": {"code": "IAC", "name": "Immigration and Asylum Chamber"}, "role": "Judge"}],
            "pending": true}],
 "total": 1, "page": 1, "page_size": 25}
```

## Assignments

`POST /api/admin/assignments` body `{"user_id": uuid | null, "email": str | null, "jurisdiction": code | null, "role": str}` (exactly one of `user_id`
and `email`): **201** with the assignment. An email that belongs to someone who has signed in is assigned to them; any other email makes a
**pending** assignment, claimed at that person's first sign-in (compared case-insensitively). 400 `invalid_target`, `invalid_role`, `invalid_email`,
`invalid_assignment` (a role in a jurisdiction needs one; the global role has none), 403 per the rules, 404 `user_not_found` / `jurisdiction_not_found`,
409 `already_assigned`, 409 `jurisdiction_disabled`, 409 `ambiguous_email`.

```bash
curl -s -X POST localhost:8000/api/admin/assignments -H "Authorization: Bearer $JADMIN" -H 'Content-Type: application/json' \
  -d '{"email":"walkthrough.judge@localhost.test","jurisdiction":"IAC","role":"Judge"}'
```
```json
{"id": "f2d5a92f-…", "jurisdiction": {"code": "IAC", "name": "Immigration and Asylum Chamber"}, "role": "Judge",
 "user_id": null, "email": "walkthrough.judge@localhost.test", "pending": true}
```

The same administrator assigning a role it may not:

```json
{"detail": {"code": "assignment_not_allowed", "message": "Only a JurisdictionSuperAdministrator assigns the JurisdictionAdministrator role."}}
{"detail": {"code": "jurisdiction_not_in_scope", "message": "That jurisdiction is not the one you are working in."}}
```

A SystemAdministrator giving themselves the global role (the first JurisdictionSuperAdministrator of an environment):

```bash
curl -s -X POST localhost:8000/api/admin/assignments -H "Authorization: Bearer $SYS" -H 'Content-Type: application/json' \
  -d '{"user_id":"<their own id>","jurisdiction":null,"role":"JurisdictionSuperAdministrator"}'
```
```json
{"id": "1e37ac18-…", "jurisdiction": null, "role": "JurisdictionSuperAdministrator", "user_id": "c72e94fd-…", "email": "sysadmin@localhost.test", "pending": false}
```

`DELETE /api/admin/assignments/{id}`: **204**. A user's assignment, or a pending one (by the id the user list gave it; the person then gets nothing
at first sign-in). 404 `assignment_not_found`, 403 per the rules.

`PATCH /api/admin/assignments/{id}` with `{"tester": true|false}`: **200**, the assignment. Puts a Judge or LegalTextManager role in its
jurisdiction's test group, or takes it out: the test group sees the jurisdiction, and its templates, while they are at stage `test`. The same rules
as giving the role (403), 404 `assignment_not_found`, 400 `invalid_assignment` for any other role. Audited as `test_group.added` or
`test_group.removed` (nothing, if it already was). `GET /api/admin/users?tester=true` lists only the test group (with `jurisdiction=`, of that one).

A role change reaches the person when their token is next minted (within `APP_JWT_TTL_SECONDS`, 300 s by default; at once for a deactivation, which
is checked on every request).

## Deactivating

`POST /api/admin/users/{id}/deactivate` and `/reactivate` (`users.manage` or `accounts.manage`): **204**, idempotent. A deactivated user is refused
403 `user_deactivated` on their next request, in every jurisdiction, and cannot sign in. Nobody deactivates themselves (403 `cannot_deactivate_self`).

* The **JurisdictionSuperAdministrator** (`accounts.manage`, DIAAT-406) reaches any account: JurisdictionAdministrators, other
  JurisdictionSuperAdministrators and users who hold roles in several jurisdictions included.
* A **JurisdictionAdministrator** (`users.manage`) reaches only users whose roles are all in the jurisdiction it acts in: 404 `user_not_found` for a
  user it cannot see; 403 `assignment_not_allowed` for one who also works in another jurisdiction (remove their roles in yours instead) or who holds
  an administrator role.
* A SystemAdministrator deactivates nobody. The scope is the **role** the caller acts in: a SystemAdministrator who acts in a stored role has that
  role's scope and rights only.
* Nobody deactivates or reactivates an account that holds **SystemAdministrator** (DIAAT-407): 403 `assignment_not_allowed` ("You cannot deactivate
  or reactivate this account"), whoever asks and whatever else the account holds. The user list does not mark these accounts (they stay invisible,
  DIAAT-403), so the screens offer Deactivate and the API refuses it. The API tells from `user.sysadmin`, the Entra claim of that person's latest sign-in (migration 0014; seeded from the retired
  `user.role` for those who have not signed in since). It grants nothing: permissions still come from the token. Someone whose Entra role is removed
  can be deactivated again once they have signed in without it. A deactivated holder is reactivated in the database, not in the app.

## Role-change history

`GET /api/admin/role-history?jurisdiction=&user=&page=1&page_size=50` (`role_audit.read`): newest first. A JurisdictionAdministrator reads those of the
jurisdiction it acts in (`jurisdiction=` for another is 403 `jurisdiction_not_in_scope`); the JurisdictionSuperAdministrator reads every jurisdiction's
and the global changes (appointments of JurisdictionSuperAdministrators, deactivations of users of several jurisdictions), or one jurisdiction's with
`jurisdiction=` (DIAAT-406). `user=<id>` narrows either to the changes made to that user (a user leaving a jurisdiction included): across all
jurisdictions for the JurisdictionSuperAdministrator, in its own for a JurisdictionAdministrator. A role given to an email before its owner first
signed in is included by the assignment they claimed: each claim is audited as `assignment.claimed` (user and assignment id; not itself listed),
and every grant and removal records its `assignment_id`. A grant to the same address that was removed before anyone claimed it is not linked. `change`
is one of `assignment.added`, `assignment.removed`, `test_group.added`, `test_group.removed`, `user.deactivated`, `user.reactivated`, `membership.leave`, `access_request.approved`,
`access_request.rejected` (an approved request is one row per role).

```json
{"items": [{"id": "…", "timestamp": "2026-11-09T21:27:18Z",
            "actor": {"id": "…", "email": "jadmin-iac@localhost.test"},
            "actor_context": {"jurisdiction": "IAC", "role": "JurisdictionAdministrator"},
            "target": {"id": "…", "email": "no-role@localhost.test"},
            "change": "access_request.approved", "jurisdiction": "IAC", "role": "LegalTextManager"}],
 "total": 7}
```

`actor_context` is null when the actor acted as SystemAdministrator; `target.id` is null, and `target.email` the address,
for a person who has not signed in. (The audit log keeps an email only for such a target: there is no user to name.)

A SystemAdministrator is not named: a change made acting as SystemAdministrator (the audit row carries `by_system`, or that context) shows
`"actor": {"id": null, "email": "system administrator"}` and a null `actor_context` to every reader. One acting in a stored role has only that role's rights
(DIAAT-403), and is stamped with the role and shown as its holder.

Every role change, access request and feature flag change is written to the audit log **in the same transaction** as the change (`audit.stage_audit`,
fail-closed): if the row cannot be written the change is not made (500), so a committed change always has its history row. The audit of everything
else (refusals, recording access, jurisdiction edits) stays fail-open.

## Access requests

For any signed-in user, with or without a role (someone who holds roles may ask for one in another jurisdiction, or another role in one of theirs):

* `POST /api/access-requests` body `{"jurisdiction": "IAC", "roles": ["Judge", "LegalTextManager"]}` -> **201** `AccessRequest`
  `{id, jurisdiction: {code, name}, roles, status, created_at, decided_at, reason}`. 400 `role_not_requestable` for anything but Judge and
  LegalTextManager (400 `roles_required` for none), 404 `jurisdiction_not_found` (unknown, disabled, or in draft or test: DIAAT-357), 409 `duplicate_request` (an identical
  pending request), 409 `already_assigned` (they hold a requested role there), 409 `too_many_pending_requests` (five are waiting already: withdraw one). 429 `too_many_requests` (ten made in the last 24 hours, decided or not: asking, withdrawing and asking again would email the approvers each time).
  403 `permission_denied` while acting as SystemAdministrator (DIAAT-407): a caller in a context needs `access.request`, which every role but
  SystemAdministrator holds. With no context (no role yet, or several held and none chosen) asking still works, and a SystemAdministrator acting in
  another role asks as that role does.
* `GET /api/access-requests/mine` -> every request they made, newest first.
* `POST /api/access-requests/{id}/withdraw` -> the request, `withdrawn`. 404 for someone else's, 409 `request_not_pending` once decided.

For an approver (`access.approve`: a JurisdictionAdministrator of the jurisdiction it acts in only, DIAAT-406; a JurisdictionSuperAdministrator and a SystemAdministrator are refused):

* `GET /api/admin/access-requests?status=pending` (`pending` by default; also `approved`, `rejected`, `withdrawn`, `all`) -> `AccessRequest` plus
  `"requester": {id, email, name}`, oldest first.
* `POST /api/admin/access-requests/{id}/approve` and `/reject`, body `{"reason": str | null}` (optional, at most 500 characters) -> the request. Approving
  writes the requested assignments **in the same transaction** as the new status (a role already held is left as it is); if that fails the request stays pending.
  403 `jurisdiction_not_in_scope` for another jurisdiction's request, 403 `own_request` for your own (nobody decides their own request: another
  JurisdictionAdministrator does), 404 `request_not_found`, 409 `request_not_pending` once decided (also if withdrawn), 409 `jurisdiction_disabled` (approving only).

```json
{"id": "febfd968-…", "jurisdiction": {"code": "IAC", "name": "Immigration and Asylum Chamber"}, "roles": ["Judge", "LegalTextManager"],
 "status": "approved", "created_at": "2026-11-09T21:27:17Z", "decided_at": "2026-11-09T21:27:17Z", "reason": "Welcome to the IAC"}
```

The requester's next `POST /api/auth/session` has the new assignments, and `me.pending_requests` (pending ones only) no longer lists it.

### Email (GOV.UK Notify, DIAAT-398)

After the response (never failing or delaying it): a new request emails every active JurisdictionAdministrator of its jurisdiction (who alone decide
it, DIAAT-406), once each (not the requester), with `requester_name`, `jurisdiction_name`, `roles` and
`link` = `{APP_URL}/admin?tab=approvals&request=<id>`, and (DIAAT-357) the product team's inbox `ACCESS_REQUEST_TEAM_EMAIL`
when set, the same but with `link` = `{APP_URL}/` (once if it is also an approver's address, never the requester's); an approval or rejection emails the requester `jurisdiction_name`, `roles`, `outcome`
(`approved`/`rejected`) and `link` = `{APP_URL}/`; a withdrawal emails nobody. The reason is not in an email. Settings:
`GOV_NOTIFY_API_KEY` (as the pipeline's), `GOV_NOTIFY_TEMPLATE_ACCESS_REQUEST` and `GOV_NOTIFY_TEMPLATE_ACCESS_DECIDED` (template ids),
`ACCESS_REQUEST_TEAM_EMAIL` (blank: approvers only). With no key
nothing is sent and the log says what would have been (no addresses):

```
GOV.UK Notify is not configured: would send email=access_request template=(no template id set) to 4 recipient(s)
```

A send that fails is logged with the exception's type only. Seeding the key in Key Vault and the chart is Phase 8, not done here.

## Feature flags

`GET /api/admin/feature-flags` and `PUT /api/admin/feature-flags/{name}` body `{"value": true|false}` (`feature_flags.manage`: acting as SystemAdministrator
only). Both answer `{"flags": [{name, value, description, updated_at, updated_by, requires, in_effect}]}`; `updated_by` is the email of whoever set it
last (null while it has its default, which comes from configuration: `DICTATION_ENABLED`). `requires` (DIAAT-433) lists the flags that must also be on
for this one to do anything (empty for most; `long_recordings_enabled` requires `async_upload_preparation`), and `in_effect` is true when the flag is on
and so is every flag it requires: a flag can be on and not in effect. The PUT does not refuse such a combination. The flags listed (and settable) are `dictation_enabled`, and, from DIAAT-408, `async_upload_preparation` and
`long_recordings_enabled` (both off by default; defaults `ASYNC_UPLOAD_PREPARATION`, `LONG_RECORDINGS_ENABLED`; see [long-recordings.md](long-recordings.md)), and, from DIAAT-428,
`multi_day_hearings` (off by default; `MULTI_DAY_HEARINGS`), and, from DIAAT-458, `transcript_announcements`
(off by default; `TRANSCRIPT_ANNOUNCEMENTS`), and, from DIAAT-461, `feedback_reports` (off by default; `FEEDBACK_REPORTS`), and, from DIAAT-531,
`hearing_assistant` (off by default; `HEARING_ASSISTANT`), and, from DIAAT-573, `live_translation` (off by default; `LIVE_TRANSLATION`), and, from DIAAT-547, `redesign`
(off by default; `REDESIGN`): the one redesign switch, the rollout and the rollback in one step. On: everyone gets the redesigned app. Off: everyone gets the app as it
was before the redesign, and nothing saved is deleted. It is the only redesign flag in the list and the only one a PUT accepts. The 15 other redesign flags follow it and are
**not** in the list: `redesign_shell`, `redesign_front_door`, `redesign_hearings`, `redesign_today`, `redesign_add_recording`, `redesign_new_hearing`, `redesign_manage`, `hearing_workspace`
and `templates_redesign` each equal `redesign` (no setting, no stored value), and `hearing_records`, `union_roles`, `hearing_draft_routes`, `transcript_export`, `decision_tab`
and `template_versioning` are each on only when their environment setting (`HEARING_RECORDS`, `UNION_ROLES`, `HEARING_DRAFT_ROUTES`, `TRANSCRIPT_EXPORT`, `DECISION_TAB`,
`TEMPLATE_VERSIONING`) is true **and** `redesign` is on; set per environment after the sign-off the README records for each, not by an administrator. A stored row of
any of the 15 is ignored, and a PUT of one of their names is refused exactly as an unknown flag is (404 `flag_not_found`, nothing written, nothing audited). `GET /api/flags` still
sends all 15 as effective values (`hearing_records` is also guarded by D38: false in production until the retention rule is agreed). 404 `flag_not_found`;
a value that is not a JSON boolean is 422. Audited as `feature_flag.changed` with `flag`, `from`, `to` and `acted_as`.

```json
{"flags": [{"name": "dictation_enabled", "value": false, "description": "Whether dictation (…) is switched on for every user.",
            "updated_at": "2026-11-09T21:27:30Z", "updated_by": "sysadmin@localhost.test", "requires": [], "in_effect": false},
           {"name": "long_recordings_enabled", "value": true, "description": "Accept recordings longer than 4 hours, (…)",
            "updated_at": "2026-11-09T21:28:02Z", "updated_by": "sysadmin@localhost.test",
            "requires": ["async_upload_preparation"], "in_effect": false}]}
```

`GET /api/flags` (any signed-in user, no context needed) then answers `{"dictation_enabled": false, "max_recording_seconds": 14400}` at once (`max_recording_seconds` is the
longest recording the upload accepts now: 14400, or `MAX_AUDIO_DURATION_SECONDS` while both recording flags are on), and every dictation route is 403
`dictation_disabled`. The flag is cached in each API process for 5 seconds (`feature_flags.CACHE_TTL_SECONDS`) so the per-request check is one database
read per process per 5 seconds; the PUT clears the cache of the process that took it, other replicas see it within 5 seconds.

## Jurisdictions

`GET /api/admin/jurisdictions` and `PUT /api/admin/jurisdictions/{code}` keep their shapes (`jurisdictions.manage`, the JurisdictionSuperAdministrator's, for
any jurisdiction; a JurisdictionAdministrator has none since DIAAT-406). Creating one, and changing `name`, `enabled`, the stage, display name or service of one,
also needs `jurisdiction.create` (also the JurisdictionSuperAdministrator's). There is no `auto_enrol` and no members endpoint any more. Errors on this endpoint are
`{code, message}` like the others (409 `edit_conflict` for a stale `version`, `already_exists` for adding one that exists). A jurisdiction's screen wording by code:

* `GET /api/admin/jurisdictions/{code}/wording` -> `{code, name, keys, wording, version}`
* `PUT /api/admin/jurisdictions/{code}/wording` body `{"wording": {key: text}, "version": "<as read>"}` -> the same. 400 for an unknown key, 404 for an unknown
  jurisdiction, 409 if it changed since `version`. `jurisdiction.wording.edit`: a JurisdictionSuperAdministrator, any jurisdiction's; nobody else (a
  JurisdictionAdministrator and a SystemAdministrator included).

Screen wording is the UI labels (`WORDING_KEYS`), not legal text (Document Content, the LegalTextManager's). Only the JurisdictionSuperAdministrator
edits it, here; the in-jurisdiction route `/api/jurisdictions/wording` was removed (DIAAT-406).

A jurisdiction's uploaded Word templates (`/api/admin/jurisdictions/{code}/templates...`, DIAAT-344) are `templates.manage`: a JurisdictionAdministrator, in the
jurisdiction it acts in only (403 `jurisdiction_not_in_scope` for another).

`POST /api/admin/jurisdictions/{code}/templates/inspect` (DIAAT-563, `templates.manage`) takes the same raw `application/octet-stream` body and
URL-encoded `X-Upload-Filename` as the upload, and creates nothing. It returns `{file_name, size, name_suggestion, boxes: [{key, label, kind, count}],
counts: {text, dropdown, date}, proposals: {box key: field}}`. It refuses what the upload refuses, with the same words: 413 over 2 MB, 400 for a name
that is not `.docx`, and 400 for a file that is not a Word document, has macros, embedded objects or fetching fields, or has no fill-in boxes.
`POST .../templates` also reads the optional URL-encoded headers `X-Template-Name` (trimmed, 1 to 200 characters; 400 "There is already a template
called “…” in this jurisdiction." when taken, nothing stored) and `X-Template-Service`. Without a name the name comes from the file's name and is
numbered when taken, as before.

`POST /api/admin/jurisdictions/{code}/templates/{template_id}/preview-blocks` (DIAAT-563, D10, `templates.manage`) takes the body of `.../preview`
(`{values, version}`), fills the template exactly as it does (the same refusals: 400 `template_not_ready` and `template_values_invalid` with
`problems`, 409 when it changed since `version`) and returns the filled document as blocks for the on-screen preview, in document order:
`{blocks: [{kind: heading | paragraph | list_item | table_row, level?, text, runs?: [{text, bold?, italic?, underline?}], cells?, dictated?, tag?}],
dictated_tags, truncated}`. Body paragraphs and table rows are read; headers, footers, images and shapes are left out, and so is a block with no text.
Where the judge's dictation goes the block carries the preview's sample text and `dictated: true` with the section's `tag`. The text is cut at a block
at 200 KB (`truncated: true`). It is an approximation of the Word file: the .docx from `.../preview` stays the document a judge would get. Nothing is
created or stored.

`POST /api/admin/jurisdictions/{code}/templates/{template_id}/revision/discard` (DIAAT-563, D32, `templates.manage`) takes `{version}` (the concurrency token, 409
`edit_conflict` when stale) and throws away the version in progress: the live version's name, service, file and fields are put back as the working copy as a new
numbered version (the history is not rewritten), and `live_version` and `revision_stage` are cleared. What judges get, the template's own stage, its sign-off and
its sharing do not change. 409 `edit_conflict` ("There is no version in progress to discard.") when none is in progress. It works whatever `template_versioning`
says, so versions can be discarded before the flag is switched off. The audit record is `template.edit` with `{change: "version_discarded", version, live, stage,
sign_off}`: `version` is the number the discard made and `live` the live version it went back to.
`POST .../templates/{template_id}/history/{number}/restore` (Go back) with `template_versioning` (and `templates_redesign`) on does not reach judges for a Live template: it
starts a version in draft with that content (or, with a version in progress, replaces its working copy and puts it back to draft); the working copy may carry
problems as a draft does. Its audit record is `template.edit` with `change` `version_started`, `version_saved` or `version_moved`, `restored_from` and, as for a save, `live_version`,
`revision_stage` and `version`. With the flags off, or for a Draft or Test template with none in progress, it is as before (`change: "restored"`).

## Feedback (DIAAT-461)

`GET /api/admin/feedback?kind=&page=1&page_size=50` (`feedback.read`, the SystemAdministrator's): the reports sent with `POST /api/feedback` and kept,
newest first, of one `kind` (`problem`, `idea` or `praise`) if it is given; `page` up to 10,000 and `page_size` up to 200. A report is kept
`FEEDBACK_RETENTION_DAYS` (30 by default) after it was received: an older one is not listed, and the worker's hourly sweep deletes it with its
recording. `counts` are of every report kept, whatever `kind` asks for.

```json
{"reports": [{"id": "5f0c2a91-…", "received_at": "2026-12-11T10:42:07Z",
              "sender": {"name": "Judge Example", "email": null}, "may_contact": false,
              "kind": "problem", "impact": "stuck", "description": "…",
              "jurisdiction": "IAC", "role": "Judge", "hearing_id": "…", "day_id": null,
              "recording": {"mime_type": "video/webm", "duration_seconds": 48.0, "with_voice": true},
              "technical": {"page": "/recording/jobs/:id", "browser": {"name": "Edge", "major": 131}}}],
 "counts": {"all": 3, "problem": 1, "idea": 1, "praise": 1},
 "page": 1, "page_size": 50, "retention_days": 30}
```

`sender.name` is null if the sender's account has no name, and `sender.email` is there only if they said they may be contacted. `jurisdiction`, `role`
and `technical` are null if they chose not to send the page's details. Audited as `feedback.view`, with the kind, the page and how many reports were
shown; what was written is never audited.

`GET /api/admin/feedback/{id}/recording` (`feedback.read`): the report's screen recording, as its type (`video/webm` or `video/mp4`), whole or the byte
range a `Range` header asks for (206). 404 `Recording not found` if no such report is kept, or it has none. Audited as `feedback.play`, one row a
request, with `partial` for a range, as the hearing audio route does: when the body ends, or FAILED with the reason (`http_404`, `http_416`, `error`,
or why the body ended early) if it is not all sent.

## A recording's history

`GET /api/v1/jobs/{id}/history?page=1&page_size=50` (`recording.audit.read`, the recording's owner acting as a Judge in its jurisdiction): newest first.

```json
{"items": [{"id": "445d58de-…", "timestamp": "2026-11-09T21:27:58Z", "action": "transcript.accept",
            "actor_label": "Judge (IAC)", "actor_role": "Judge", "outcome": "success"}],
 "total": 3}
```

`action` is one of `job.submit`, `transcript.view`, `transcript.edit` (a correction, a merge, a baseline), `transcript.rename_speaker`, `transcript.rollback`,
`transcript.accept`, `audio.export`, `transcript.export` (a hearing's transcript file, DIAAT-561; the row is about the hearing, so it is in
`GET /api/v1/hearings/{id}/history`; the dictation `/download` rows of the same name are for a document and are not listed), `job.delete`, and for a hearing `hearing.add_recording`,
`hearing.edit`, `hearing.delete`. `actor_label` is the owner's name for their own actions; an action by anyone else (a refused attempt) is
"Another user" with no role. **No transcript text** is in the answer or in what is audited (a row holds a kind of edit, a segment id, word positions). Anyone
but the owner gets the 404 of a recording they cannot see (another Judge, or the owner acting in another jurisdiction); a role without the permission gets 403
`permission_denied`, as on every recording route. The history of a deleted recording cannot be read (the recording is gone).

## A hearing's transcript export

`GET /api/v1/hearings/{id}/transcript-export?format=docx|txt&day=all|<job_id>` (`recording.own`, the hearing's owner in its jurisdiction; DIAAT-561, behind the
`transcript_export` flag): the hearing's corrected transcript as a Word or text file, every day or one. One `transcript.export` audit row (object type `hearing`)
says who, which days, the format and how it ended; never the reference or any text. A refusal other than "not your hearing" is
`{"detail": {"code": ..., "message": ...}}`: 404 `transcript_export_off` (flag off), 404 `day_not_found` (`day` is not a day of this hearing), 409
`no_transcript`, 413 `export_too_large` (export a day at a time), 503 `export_timeout` (with `Retry-After`). A hearing that is not the caller's, or one of
whose days is not, is the plain 404 `Hearing not found`.

Each new entry of a segment's own correction history (`correction_history` in the stored transcript) now also records `actor_id` and `actor_role`; they are
not sent to the browser.
