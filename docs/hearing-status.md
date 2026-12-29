# Hearing status: the mapping from every existing status (DIAAT-549b, D3)

A hearing has one status, one of seven, computed on the server by `status_of` in
`src/transcribe_api/domain/hearing_status.py`. The list, the workspace header, Today and the command palette all
show the status the API returns (the key and the label), so there is one table and the web keeps none.

**Status: first draft for the product owner to confirm** (D3 makes this table a DIAAT-549a deliverable).
Sign-off: TODO(owner): the product owner writes their name and the date here. Not yet confirmed by anyone. Nothing in
this file is decided beyond D3 itself.

The web app has its own half of this mapping, `docs/hearing-status-mapping.md`
in the `transcribe-web` repository (on its DIAAT-547 branch until that merges) (`lib/hearings/status.ts`: the seven words, their order and how the web shows them).
This file is the API's half (the rule and the inputs it reads). The two must agree; if one changes, change the other.

## The seven statuses, in the order the rule tries them

The first that applies is the status.

| Key | Label | When |
|---|---|---|
| `issued` | Issued | The stored decision is `issued`; or there is no stored decision and the dictation carries the `Done` tag. A stored decision wins over the live `Done` tag, so a reopened decision is not Issued. |
| `attention` | Needs attention | At least one day failed, even when other days are complete or still processing. |
| `ready` | Ready to issue | The stored decision is `ready`. An explicit judge action, never inferred from a complete transcript. |
| `drafting` | Drafting decision | The stored decision is `draft`; or there is no stored decision and a dictation was submitted or the workspace has content. |
| `review` | Needs review | There is at least one day, every day is complete, and the number of passages to check is known and greater than 0. |
| `transcribing` | Transcribing | At least one day is still processing. |
| `draft` | Draft | Anything else (see the cases below). |

The function never returns a blank, an unknown or nothing for any combination of inputs. The API never returns the
old words (Done, To review, Pending, Processing, Completed, Failed, "Processing...").

## Where each input comes from

### A recording day: `transcription_job.status`

A day is one recording job. Its state comes from `hearings.day_state`, the one place a job status is turned into a
day state.

| `JobStatus` value | Day state |
|---|---|
| `pending` | processing |
| `submitted` | processing |
| `running` | processing |
| `succeeded` | complete |
| `failed` | failed |

### The stage of a day: `job_progress.Stage`

The stage says how far a processing day has got. Every stage of a day that is not finished is **processing** for the
status: the status does not change as a day moves from one stage to the next.

| `Stage` value | Meaning | Day state |
|---|---|---|
| `queued` | pending, not yet taken by the worker | processing |
| `preparing` | pending, preparation started | processing |
| `transcribing` | submitted or running, some part not yet succeeded | processing |
| `assembling` | submitted or running, every part succeeded | processing |
| `completed` | succeeded | complete |
| `failed` | failed | failed |

### Several days: the counts, not the roll-up

`hearings.hearing_status(days)` returns `processing`, `completed`, `failed` or `partial`. It is **not used** for
the status. The status reads the counts `days_total`, `days_complete`, `days_failed` and `days_processing`, because D3
puts a current failure before Transcribing even when another day is still processing (the roll-up would say
`processing`).

| Days | Day counts | Status (no decision, no dictation, no workspace content) |
|---|---|---|
| none (a hearing with no recording) | 0 total | Draft |
| 1 day, processing | 0 complete, 0 failed, 1 processing | Transcribing |
| 1 day, failed | 1 failed | Needs attention |
| 1 day, complete, passages to check > 0 | 1 complete | Needs review |
| 1 day, complete, no passages to check | 1 complete | **Draft** |
| 1 day, complete, passages not known | 1 complete | **Draft** (unknown is never Needs review) |
| 2 days, both complete, passages > 0 | 2 complete | Needs review |
| 2 days, one complete, one failed | 1 complete, 1 failed | Needs attention |
| 2 days, one complete, one processing | 1 complete, 1 processing | Transcribing |
| 2 days, one failed, one processing | 1 failed, 1 processing | Needs attention |
| 2 days, both failed | 2 failed | Needs attention |

The failed day is named by `failed_day_ids` in the summary (DIAAT-549b, the summary API below).

The web's `statusLabel` override on a multi-day hearing is retired: the one table replaces it.

### The passages to check: `passages_to_check`

The live `JobResponse.accuracy.low_confidence_count`, summed over complete days, announcements excluded (DIAAT-549b,
the review-count cache, supplies it without loading transcripts).

| Value | Meaning |
|---|---|
| `null` | not known yet; never Needs review |
| `0` | none |
| greater than 0 | some |

### A dictation: `Transcription` and the `Done` tag

A `Transcription` is a submitted decision document. "Done" is a `Tag` named `Done`, compared case-insensitively.

| Live state | `dictation` | Status while there is no stored decision |
|---|---|---|
| no dictation | `none` | (decided by the other inputs) |
| a `Transcription` with no `Done` tag | `submitted` | Drafting decision |
| a `Transcription` with the `Done` tag | `done` | Issued (the web relabels Done as Issued, D28) |

A judge can link a dictation to a hearing (DIAAT-554: `PUT /api/hearing-records/{id}/dictations/{id}`, never automatic, D2). A
linked dictation is folded into its hearing's row, and one that is not linked is an item of its own (D20).

### The workspace: `workspace_has_content`

True when the hearing's workspace has any dictated entry, notes or answer (DIAAT-558, the hearing workspace); false when there is no
workspace or it is empty. With no stored decision, true makes the status Drafting decision.

### The stored decision: `decision_state`

`none`, `draft`, `ready` or `issued`. The stored decision (DIAAT-562) is not built yet, so the summary reports `none` for every row
and the live `Done` tag and the dictation decide. When a stored decision exists it wins over the live `Done` tag.

## Cases the product owner should look at

1. **A completed recording with no decision is Draft** (D3, Phase 1: Ready to issue appears once the decision work
   (DIAAT-562) ships; Needs review and Drafting decision already come from the summary API). A completed recording with nothing to check is
   also Draft, not "Ready" or "Complete".
2. **A failed day beats everything but Issued**, including a hearing whose notes or draft decision are well advanced
   (a failed recording with 230 words of notes and no decision is Needs attention).
3. **A reopened decision is not Issued**: a stored decision wins over the `Done` tag, so a dictation tagged Done
   whose decision was reopened to `draft` shows Drafting decision.
4. **A submitted dictation is Drafting decision, not Issued, until it carries the `Done` tag.**
5. **Needs review needs a known count.** While the count is not known the status is Draft (or Transcribing, or
   whatever else applies); the web shows "checking" for the count and never a wrong one.

## The report for sign-off

Two read-only commands print the number of items per status, counts only (no reference, name or id). The person who signs
off reads one before release: every item has exactly one of the seven, and the line "Items with a blank or unknown status"
is 0.

**`python -m transcribe_api.domain.hearing_summary report [--json]`** counts the items **as `GET /api/hearing-summary`
returns them**, for every judge and jurisdiction, a page at a time: the day counts, workspace content, a dictation linked to a
hearing (folded into the hearing's row, so it is not counted on its own), the Done tag, and the passage counts. It reads the
passage counts **from the cache only** (it works nothing out and writes nothing), so run
`python -m transcribe_api.domain.review_counts warm` first; the line "Hearings with a complete day and no passage count in
the cache" says how many it could not see (they are counted as Draft, never Needs review). Dictation rows follow the
`dictation_enabled` switch, as the endpoint does (R4). There is no stored decision (DIAAT-562) to count yet, so a decision's state comes from the dictation alone.

**`python -m transcribe_api.domain.hearing_status report [--json]`** (the earlier one) reads the day statuses of every
recording and every submitted dictation, one per hearing or dictation, and counts workspace content, linked dictations and
passage counts as none, no and unknown.

## The summary API (`GET /api/hearing-summary`)

One list of the caller's own hearings and dictations (D20: separate rows, no merge by case number) with `status` and
`status_label` from this table, `recording` (`state`, `days`, `days_complete`, `days_failed`, `days_processing`,
`failed_day_ids`, `progress_percent`, `duration_seconds`, `passages_to_check`), `notes`, `decision`, `dictation_ids` and
`last_activity_at`. `recording.state` is `none` (no day), `failed` (every day failed), `partial` (one failed and another is
complete or still going), `processing` (a day is going and none failed) or `ready` (every day succeeded). It differs on
purpose from the live roll-up `hearing_status`: that says `processing` whenever a day is still going, even if another
failed. `passages_to_check` is the sum over the complete days, and `null` until every complete day's count is known (a cold
cache works out a few at a time), which is never Needs review. A dictation row appears only if the dictation list would show
it (`is_transcription_showable`), and not at all while `dictation_enabled` is off.
