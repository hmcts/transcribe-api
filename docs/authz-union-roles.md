# Union of roles: the policy note (DIAAT-555, D1)

**Status: PROVISIONAL and UNCONFIRMED by security.** Written for security to read and confirm (D1 (2)). Three
points are still open: the audit wording, the 5-minute delay before a role change takes effect (BD-B) and the
self-removal rule (BD-C). Do not switch `union_roles` on anywhere until security has confirmed them. Nothing here
is in force until the flag is switched on, and the flag is off everywhere. The code that does it is
`backend-10-union-evaluation` (permissions), `backend-11-union-context-api` (the context API) and
`backend-12` (the audit rows); all three are built behind the flag, and this note is what security is asked
to confirm before the flag is used.

Confirmed by: `TODO(security)`: name and date of the person who confirms the audit wording, the 5-minute delay
(BD-B) and the self-removal rule (BD-C). Until then this note describes a default, not an agreement.

Background: [`authz-permissions.md`](authz-permissions.md) (the role map and how a request is decided),
[`authz-token-and-context.md`](authz-token-and-context.md) (the token and the context). DIAAT-390 (decided
5 November: one active role, not the union) is superseded for the redesign by D1 (decided 17 December), once the
flag is on. Phase 1 is unchanged.

## What the union is

**The union is across the roles a user holds in the one jurisdiction they act in.**

* A user with Judge and JurisdictionAdministrator in ET, acting in ET, has the permissions of both at once.
* The same user acting in IAC, where they hold only Judge, has only Judge's permissions there.
* A user with a role in ET only, who sends a request naming IAC, is refused with 403, as today
  (`jurisdiction_not_in_scope`, or `context_changed` 409 for a stale tab).
* Only the three jurisdiction roles are ever combined: Judge, LegalTextManager and JurisdictionAdministrator.
  D1 also names a "JudicialAssistant"; there is no such role in the code (JA means JurisdictionAdministrator).
  The role-combination matrix is therefore over three roles: seven non-empty subsets (BD-A).

| Roles held in the jurisdiction acted in | Permissions |
|---|---|
| Judge | 10 |
| LegalTextManager | 7 |
| JurisdictionAdministrator | 8 |
| Judge + LegalTextManager | 13 |
| Judge + JurisdictionAdministrator | 15 |
| LegalTextManager + JurisdictionAdministrator | 11 |
| Judge + LegalTextManager + JurisdictionAdministrator | 17 |

(The counts are the size of the plain union of the role map in `authz-permissions.md`. The test
`tests/unit/test_role_union_parity.py` computes them from the fixtures and fails if this table drifts.)

None of the seven has `accounts.manage`, `feature_flags.manage`, or any other global-only permission, and none
has `recording.any.*` or `dictation.any.read` (granted to no role).

## What stays separate

**Global roles stay separate** (D1 (3), DIAAT-406):

* `JurisdictionSuperAdministrator` (held with no jurisdiction) and `SystemAdministrator` (the Entra `roles`
  claim, copied into the token as `sysadmin`, acted in only as its own context, DIAAT-403) remain contexts of
  their own, under "All jurisdictions" in the picker and under Manage in the UI.
* Their permissions are never mixed into a jurisdiction context, and a jurisdiction context never gains them.
  A JurisdictionSuperAdministrator who is also a Judge in ET has no Judge permissions in the global context and
  no `accounts.manage` in the ET context.
* A SystemAdministrator still has no recordings and no dictation (DIAAT-389, DIAAT-392), whatever else they hold.

## Separation of duties is by data, not by role

A JurisdictionAdministrator "has no recordings or dictation" today because the role has no `recording.own`.
A person who is also a Judge acts on **their own** recordings and dictation only: every recording and dictation
query is filtered by `user_id`, not by role. So a union can never show an administrator another judge's
recordings; it only lets the same person work on their own as well as administer. `backend-10` asserts this with
a test (an administrator who is also a Judge lists only their own jobs and transcriptions, and the administrator
pages never return another judge's data). The own-data permissions (`dictation.use`, `recording.upload`,
`recording.own`, `documents.export`, `recording.audit.read`, `hearing.own`) come with the Judge role and no other.

## Audit wording

D1 (2), for security to confirm:

> Every audit record keeps the jurisdiction. It records the set of roles that applied (`active_roles`) and the
> role that authorised that action (`active_role`).

* `active_roles`: every role that applied to the request (with the union off: the one active role). Stored in a
  new nullable `audit_log.active_roles` JSONB column (migration 0030: no default, no index, a list in
  `STORED_ROLES` order). It is written on every row, whatever the flag says. Rows written before 0030 stay NULL,
  and a reader treats NULL as "the role in `active_role` only". (`held_roles`, the auth library's column, stays
  what it was: the roles held, on an `ACCESS_DENIED` row.)
* `active_role` stays a single stored role (the role history reads it: DIAAT-383, DIAAT-395).
* The **authorising role** is the first, in the order Judge, JurisdictionAdministrator, LegalTextManager
  (`PRIMARY_ROLE_ORDER`), of the roles held whose permissions include one the route accepts. For a refused
  request (no role authorised it) it is the primary role of the context.
* DIAAT-390's "every record has jurisdiction and role" still holds. D40 (audit scope for the new actions)
  asks for the same two facts on each new audited action.

## Immediacy: a role change reaches a user at the next token mint (BD-B)

The analyst's acceptance criterion "a role added or removed during a session is reflected on the next request
without re-login" **cannot be promised as "immediately"**. Permissions are derived from the token's
`assignments` claim, and nothing authorises a request by reading the database, so a change reaches a user at
the next mint. The web renews the token silently before it expires; `APP_JWT_TTL_SECONDS` is 300, so a change
takes at most 5 minutes (and no re-login). That is how it works today for the single active role (the
`app_token.py` module docstring); the union keeps it.

Security decides whether 5 minutes is acceptable (BD-B below).

## Old clients

`PUT /api/me/context` still accepts a `role`. With the union on it is accepted if the user holds it in that
jurisdiction, and then ignored (the context is the jurisdiction); this lasts one release. The advisory `X-Role`
header is accepted if it is any role the user holds there; otherwise 409 `context_changed`. The token's
`assignments` claim keeps every `(jurisdiction, role)` pair, so a token minted by this release is read by the
previous one during a rolling deploy.

## Decisions, and what would change them

| | Decision | What would change it |
|---|---|---|
| **BD-A** | The role-combination matrix is over three roles, not four: Judge, LegalTextManager, JurisdictionAdministrator (seven subsets). D1's "JudicialAssistant" does not exist. | A fourth jurisdiction role is added to the code. (The wording of D1 should be corrected in the decision log when convenient.) |
| **BD-B** | A role change reaches a user at the next token mint, at most 5 minutes, not instantly. | Security needs immediate effect: add a server-side check of assignments on every request. That is a database read per request, which the token design deliberately avoids. |
| **BD-C** | Under the union, a user cannot remove any role they act in (stricter than today's "the one you act in"). A Judge + JurisdictionAdministrator who wants to drop their own Judge role asks another administrator. | Administrators complain: relax to "not the last role giving `users.manage`". |

## How this is tested

* `tests/unit/union_fixtures.py`: the seven subsets; `expected_permissions(subset)`, an independent plain set
  union of the contract's role map (it does not call the implementation); builders for users holding several
  roles, in one or several jurisdictions, and for the global-role cases.
* `tests/unit/test_role_union_parity.py`: the fixtures against hand-written expectations; the **parity gate**
  (every route x every single role equals `permission_matrix_roles_snapshot.json`, with the union off; a user
  holding several roles still gets only the role they act in); global roles never mixed.
* `tests/unit/test_role_union.py` (`backend-10`): the pure functions; every route x the seven subsets with the flag
  on (allowed exactly by the union, else 403 `permission_denied` audited with the roles that applied); the same
  users acting as each of their roles with the flag off (today's answer); the acceptance cases (another
  jurisdiction, global roles never mixed in, scope); and over HTTP the separation of duties (an administrator who is
  also a Judge sees only their own recordings and dictations) and the assignment rules.

## What `backend-10` builds

With `union_roles` on, `context.acting_roles(user)` is every role of the token's `assignments` held in the
jurisdiction of the context (plus the context's role), in `STORED_ROLES` order; a global context or the
SystemAdministrator context is its own role alone. `authorisation.permissions_of` is `permissions_for_roles` over
those roles (the union, in `PERMISSIONS` order). `jurisdiction_scope` is unchanged. The flag is read once per
request, where the user is resolved, and set on the user (`AuthenticatedUser.union_roles`); no check reads the
database. Where one role is still needed (`GET /api/admin/me`, the role stored with a feedback report) it is
`primary_role(acting_roles)` (Judge, then JurisdictionAdministrator, then LegalTextManager); a correction's history
entry records `authorising_role(user, ("recording.own",))`, which is always Judge. The assignment rules, the
roles `GET /api/admin/roles` lists and the self-removal rule (BD-C) read `acting_roles`. With the flag off every
one of these is `(ctx.role,)`, so nothing changes. The context API is `backend-11`.

## What `backend-12` builds (the audit rows)

* `AuditContext(jurisdiction_id, role, roles)` is stamped when the token is resolved
  (`token_auth._stamp_audit_context`): `roles` is the set that applies (`roles_acted_in`: with the flag off the
  context's one role) and `role` its primary role. `audit_context_fields()` returns `active_jurisdiction_id`,
  `active_role` and `active_roles` (a list; all three `None` with no context: a worker, a request before a context
  is chosen), so every writer that uses it (`write_audit_event`, `record_audit`, `stage_audit`, `audited`, the
  recording area's audit interface) records the set with no change of its own.
* **After a permission check passes**, `enforce_permission` re-stamps the request's audit context with
  `role = authorising_role(user, wanted)` (flag on only; the set and the jurisdiction are kept). Every row written
  later in that request, including a streamed response's row (built when the handler constructs it), carries the
  role that authorised **that route**: a JurisdictionAdministrator who is also a Judge is audited as Judge on a
  Judge route and as JurisdictionAdministrator on an administrator route. It is the same `ContextVar` the token
  stamp uses, set in the async dependency, so an async handler sees it and a plain `def` handler sees it too (the
  threadpool copies the context when the handler is called, after the dependencies ran).
* A refusal writes `ACCESS_DENIED` before any re-stamp: `active_role` is the primary role, `active_roles` the
  set, `held_roles` the same set.
* With the flag off nothing is re-stamped, and the row is what it was plus `active_roles = [role]`.
* The readers are unchanged: the role history (`user_admin`) and the job history (`job_history`) read
  `active_role`, a single stored role. Showing `active_roles` in the role history is not built.
