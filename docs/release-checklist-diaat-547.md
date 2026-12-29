# Release checklist: the BenchNotes redesign API (DIAAT-547, phase 2b)

The order to release the API half of phase 2b in, and what must stay off. The flags are described in the README
(the table under "Recording length and size limits"); the migrations are in `alembic/versions/0028` to `0032`. Do the steps in order.

## 1. Migrations 0028 to 0032 run before the new pods serve

The new pods write columns and a table that the old schema lacks: `audit_log.active_roles` (every audited action
writes it, 0030), `hearing` columns (0028), `transcription_job.review_counts` (0029), `transcription.hearing_id` and
`reference_key` (0031) and the `hearing_workspace` table (0032). A new pod against a database that has not been
migrated fails on its first audited request.

* Every migration is additive (nullable or defaulted columns, a new table), so the previous release's pods keep
  working on the migrated schema while the rollout lasts. Migrating first is therefore safe, and not migrating first
  is not.
* Where the deployment sets `RUN_MIGRATIONS=true` (the chart does), each new pod runs `upgrade head` at startup under
  the advisory lock and only then serves, which satisfies this. Where it is `false`, or for a worker or a job that does not run
  migrations, run `alembic upgrade head` once, from the new image, and wait for it to finish before the new pods
  take traffic.
* Do not edit a jurisdiction's wording (the case reference name or the dictation stop guidance in particular) while the
  previous release's pods still serve. They save only the old wording key, leaving the new setting 0027 copied from it
  as it was, and the new setting is read first (`resolved_settings`). If it happened, save the setting again on the
  new Jurisdictions screen.
* Roll back by turning `redesign` off, not by downgrading: a downgrade drops the columns and loses what was written to
  them (`0030` and `0032` say so in their docstrings).

## 2. Warm the review counts, after 0029

Run once, after migration 0029 has been applied and before judges are sent to the new list:

```bash
python -m transcribe_api.domain.review_counts warm
```

Without it the first list a judge opens is cold: "passages to check" is `null` ("not known yet") for every
completed recording, because the count is worked out a few jobs at a time on read. Such a hearing shows as Draft
rather than Needs review until the cache fills, and the list is slow while it does. `warm --dry-run` says how many
jobs it would fill, and `--limit N` stops after N. It reads one transcript at a time and writes only
`transcription_job.review_counts`, so it can run while the pods are serving.

Afterwards, `python -m transcribe_api.domain.hearing_summary report` counts the items per status as the summary API
returns them (see `docs/hearing-status.md`, "The report for sign-off"); the line "Hearings with a complete day and no
passage count in the cache" should read 0.

## 3. The redesign toggle, and what stays off per environment

`redesign` is the only redesign flag an administrator sets (Admin > Feature flags, or `PUT /api/admin/feature-flags/redesign`). **It is the rollout and the rollback**: on, everyone gets the redesigned app (the nine page flags `redesign_shell`, `redesign_front_door`, `redesign_hearings`, `redesign_today`, `redesign_add_recording`, `redesign_new_hearing`, `redesign_manage`, `hearing_workspace` and `templates_redesign` all follow it); off, everyone gets the app as it was before, in full, and nothing saved is deleted. It has no production guard of its own: do not turn it on in production until the product owner has signed off the redesigned screens.

Six pieces are not pages and each needs a sign-off. They are **not** settable in the app: each is on only when its setting is true in that environment's configuration **and** `redesign` is on, so with `redesign` off the pre-redesign app is complete whatever the settings say. Set each per environment, after its sign-off, and not before:

* **`hearing_records` stays off** (setting `HEARING_RECORDS`) in every environment that holds real judges' notes until the hearing delete (DIAAT-548b, `backend-18`) ships, and until information governance, the DPO and a judicial lead agree the retention rule (D38). The retention guard (`HEARING_RETENTION_AGREED`) is a second lock on top of this, not a substitute for it, and is unchanged.
* **`union_roles` stays off** (setting `UNION_ROLES`) until the web half ships and security has confirmed `docs/authz-union-roles.md`: it changes who may do what, and the API ignores the role sent to `PUT /me/context` while it is on, so the web units that retire the role chooser must be live first.
* **`HEARING_DRAFT_ROUTES` (`hearing_draft_routes`)**: the product owner agrees the permission change (D34).
* **`TRANSCRIPT_EXPORT` (`transcript_export`)**: information governance (D8).
* **`DECISION_TAB` (`decision_tab`)**: the DIAAT-538 contract is agreed (D33).
* **`TEMPLATE_VERSIONING` (`template_versioning`)**: the product owner agrees the provisional version rules (D32).

**Ask (`hearing_assistant`) is separate**: a switch of its own in Admin > Feature flags (DIAAT-531), which does not follow `redesign` and works in the old app too. Do not switch it on for real hearings until the sign-off in `docs/ask-governance-gate.md` is recorded (D14, D15), and never set it in a chart, compose file or workflow before that. Switch `feedback_reports` on with it.

Leave `REDESIGN` unset and use the switch, which is stored. With `REDESIGN=true` and a stored *off*, a freshly started process that cannot read the database answers *on* until a read succeeds.

### The web app's own setting, `NEXT_PUBLIC_REDESIGN`

Pages shown before sign-in, and the first paint of every page, cannot read the switch. They follow `NEXT_PUBLIC_REDESIGN` in the web app's environment, and so does any page whose read of the flags fails. The web pod reads it when it starts, so changing it needs a rollout of the web app. It is off when unset.

| `redesign` switch | `NEXT_PUBLIC_REDESIGN` | What people see |
|---|---|---|
| on | not true | Signed-out pages look as before the redesign. Signed-in pages can start in the old look and change to the new one once the flags are read. Someone whose flags cannot be read gets the old app. |
| off | true | Signed-out pages look redesigned. Signed-in pages can start in the new look and change to the old one. Someone whose flags cannot be read gets the redesigned screens, although the redesign is off. **The rollback is not complete while this is so.** |

Change them in this order:

* **On:** the `redesign` switch first. Once it is staying on, set `NEXT_PUBLIC_REDESIGN=true` and roll out the web app.
* **Off:** the `redesign` switch first, because it works at once. Then remove `NEXT_PUBLIC_REDESIGN` and roll out the web app. Only then is the rollback complete.

### Rollback

Before turning `redesign` off, unless it cannot wait:

1. **Choose a time when nobody is working.** Where `hearing_records` is on, a hearing workspace that is open when the switch goes off can no longer save notes: the API refuses the save. Ask people to finish and close their hearings first.
2. **Look for template versions in progress.** A Live template with one keeps it: judges stay on the live version, and the old Templates editor can discard the waiting version but not publish it. Publish or discard each one first, on the redesigned Templates pages. To list them:

   ```sql
   SELECT j.code, t.name, t.live_version, t.revision_stage
   FROM jurisdiction_template t JOIN jurisdiction j ON j.id = t.jurisdiction_id
   WHERE t.live_version IS NOT NULL;
   ```

3. **Know what the old app does not show.** Its list is made from recordings. A hearing whose recordings have all been deleted but whose notes or decision remain, or one that never had a recording, is not visible there until the redesign is on again. Nothing of it is deleted.

Then turn `redesign` off (Manage > Feature flags, or the PUT). It takes effect at once in the process that took the change and within 5 seconds in every other replica, and the web app follows on its next load of the flags. Check `GET /api/flags`: `redesign` false and all 16 other redesign flags false. Then change `NEXT_PUBLIC_REDESIGN`, as above.

Turning the switch off changes nothing stored, so turning it on again brings the redesign back as it was. While it is off, deleting a whole hearing in the old app still deletes the notes and decision saved with it, and its confirm says so. An old row of one of the 16 flags in `system_feature_flag` (from before this change) is ignored and can stay.

The stored decision's routes are behind `decision_tab` and the `hearing_records` retention guard (`require_decision_store` in `api/decision_common.py`).
