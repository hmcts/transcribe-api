# transcribe-api

[![Unit test coverage](https://raw.githubusercontent.com/hmcts/transcribe-api/badges/unit-coverage.svg)](https://github.com/hmcts/transcribe-api/actions/workflows/postgres-tests.yml?query=branch%3Amaster)
[![Mutation score](https://raw.githubusercontent.com/hmcts/transcribe-api/badges/mutation-score.svg)](https://github.com/hmcts/transcribe-api/actions/workflows/mutation-tests.yml)

The single HMCTS Transcribe backend — one CNP component (`product: transcribe`,
`component: api`) merging the two upstream services.

Built per the target architecture: https://tools.hmcts.net/confluence/pages/viewpage.action?pageId=2004000371

Architecture and delivery diagrams: [docs/architecture](docs/architecture/README.md).

## Provenance

Code is imported from the upstream `main` branches, never edited in place:

| Upstream | Branch / commit |
|---|---|
| `hmcts/batch-audio-transcription` | `main` @ 988d797 |
| `hmcts/courtstranscribe` | `main` @ 2d73b43 |

Re-run the import reproducibly:

```bash
./scripts-import.sh <dir-containing-both-clones>
.venv/bin/python scripts-rewrite-imports.py
.venv/bin/python scripts-rename-recording-job.py
```

## Module layout

`domain` may import capabilities; capabilities must not import `domain`. That
one-way rule is what keeps the transcription capability extractable later.

```
src/transcribe_api/
├── stt/         capability A + C — file transcription (batch + fast), quality
├── realtime/    capability B — Speech token brokering, live draft, live translation backends
├── documents/   capability D + E — LLM orchestration, docx generation
├── domain/      capability F — users, roles, tags, templates, audit
├── runtime/     cross-cutting leaves — settings, db, blob, logging, security
├── api/         HTTP surface and the merged app factory
├── translation/ the live translation service's app factory (WebSocket), run as a separate workload
└── worker.py    background pollers, run as a separate workload
```

## API surfaces

Both upstream surfaces are preserved unchanged, and they do not collide:

- `/api/v1/*` — recording (13 paths). The router carries its own prefix.
- `/api/*` — dictation (32 paths)
- `/api/admin/*` — dictation privileged (14 paths)

## Branches and environments

`master` is the only long-lived branch (trunk-based).

- Branch from `master` and open the PR into `master`. Each PR gets its own preview at `transcribe-api-pr-<n>.preview.platform.hmcts.net` (HMCTS VPN needed), backed by a throwaway in-cluster Postgres. Add the `enable_keep_helm` label to keep the preview alive after the build.
- Merging to `master` deploys to AAT, then prod.
- Demo runs the images promoted to prod, via cnp-flux-config image policies (hmcts/cnp-flux-config#48971). The `demo` branch is the CNP branch for the demo Terraform only, and every `master` build overwrites it. Demo-only settings go in cnp-flux-config `apps/transcribe/transcribe-api/demo.yaml`.

## Preview environments

Every PR build deploys the API to the CFT preview cluster at `https://transcribe-api-pr-<n>.preview.platform.hmcts.net` (HMCTS VPN needed).

- Keeping it: CNP uninstalls the release at the end of each build. Add the GitHub label `enable_keep_helm` to keep it running after the build. Labels are read when the build starts, so rebuild after adding one.
- Deleting it: hmcts/cnp-pr-cleanup-aks deletes the release when the PR is closed or merged. Removing the label uninstalls it at the end of the next build.
- Sign-in: there is none. Previews set `ENVIRONMENT=preview` and `AUTH_PREVIEW_USER_ENABLED=true`, so a request without an `Authorization` header is treated as a fixed preview user (`preview-user`) holding `AUTH_PREVIEW_USER_ROLES`, still checked against `AUTH_ACCESS_ROLES`. A request that sends a token is verified as usual. The API refuses to start with the flag on in any other environment. See `domain/auth/token_auth.py`.
- Data is throwaway: Postgres, Azurite and a Speech stub run in the release. The stub (`charts/transcribe-api/files/speech_stub.py`, deployed by `templates/speech-stub.yaml`) answers the API's Azure Speech calls with fixed transcripts. The preview cluster shuts down every night, which wipes all three. Azurite is also recreated on every push, so blobs go while database rows stay.
- What works: hearing recordings, transcribed by the stub (a fixed transcript), and dictation uploads (`PUT /api/upload-audio`, picked up by the blob poller, also given a fixed transcript). Storage is Azurite through `AZURE_STORAGE_CONNECTION_STRING`; SAS URLs are signed with Azurite's account key and point at the in-cluster Azurite host, so only server-side flows use them (`DIRECT_SDK_ACCESS` stays off). Minutes and titles need Langfuse and Azure OpenAI, which previews do not have, so those steps fail and the job finishes degraded (`minutes.failed`); the transcript and its Word document are still saved. No email is sent. `POST /api/live-transcription/submission` also works. Live dictation and asking by voice (the browser Speech SDK) are not available: the stub issues no Speech tokens, so `GET /api/get-speech-token` and `GET /api/v1/ask/speech-token` return 500. Live translation works on the scripted exchange (`TRANSLATION_BACKEND=simulated`) once `live_translation` is on: the release's translation service is `transcribe-api-pr-<n>-translation`, and the API and it share an `APP_JWT_SIGNING_KEY` generated in the cluster for the release (`templates/preview-signing-key.yaml`).
- Web previews will embed this API (to be added in transcribe-web), using this chart with the same preview settings.

## Local development

```bash
docker compose up -d          # postgres + azurite
cp .env.example .env
uv sync --locked
export DATABASE_CONNECTION_STRING=postgresql://transcribe:transcribe@localhost:5432/transcribe  # alembic does not read .env
.venv/bin/alembic upgrade head
.venv/bin/python tests/data/seed_local.py   # dev personas and demo recording jobs; safe to run again
./run-local.sh                # http://127.0.0.1:8000/docs
```

`ENVIRONMENT=local` lets `POST /api/auth/session` sign in as a **dev persona**
(`X-Dev-Persona: judge-et`, `multi`, `many`, `sysadmin`, `no-role`, ...) instead of an Entra token. The
seed creates them; the token the API returns is what every other route then requires. See
[`docs/authz-token-and-context.md`](docs/authz-token-and-context.md). Put an
`APP_JWT_SIGNING_KEY` in `.env` (`.env.example` says how to generate one); deployed
environments must set it (the API refuses to start without it). Never deploy with `ENVIRONMENT=local`.

Audio is kept in Azure Blob Storage, which locally is Azurite, through `.env.example`'s
`AZURE_STORAGE_CONNECTION_STRING`. Nothing but the seed creates Azurite's containers, so run the seed
before the first upload.

The seed also gives `judge-iac` six demo recording jobs in IAC, one for each state the review pages
handle. Their audio goes to Azurite, so they are seeded only when that connection string is set and
Azurite is running; otherwise the seed says so and creates the personas alone.

Azure Speech reads a recording from its storage URL and cannot reach Azurite on your machine, so
locally recordings are transcribed by the Speech stub.

Background pollers do not run in the API process. Set `RUN_WORKERS=true`, or
run `python -m transcribe_api.worker` as a separate workload.

Azure Speech is called with the pod's workload identity (an Entra token for the
custom-subdomain `AZURE_SPEECH_ENDPOINT`, `stt/speech_auth.py`); set
`AZURE_SPEECH_KEY` only for local development against a key-enabled account.
Locally, `.env.example` points `AZURE_SPEECH_ENDPOINT` at the Speech stub on port 5100, which gives every
recording and dictation upload a fixed transcript and accepts any key. `run-local.sh` starts the stub with the
API when the endpoint is on this machine, and stops it with the API. To run the stub on its own:
`uv run python charts/transcribe-api/files/speech_stub.py`.

Uploads are converted with `ffmpeg` and probed with `ffprobe`, which the image
provides (Dockerfile). Install both to exercise uploads locally; deployed pods
refuse to start without them.

## Live translation (local)

DIAAT-573. Live translation is two parts: the API mints a session (`POST /api/translation/sessions`, a Judge with
`translation.use`, while the flag `live_translation` is on) and the translation service
(`transcribe_api.translation.app:create_app`, its own workload, the chart's `translation`) takes the browser's audio
over the WebSocket `/translation/ws` and sends back text in English and the other language. Nothing said is
stored; the audit log has the start and end of each session (`translation.session_started`, `translation.session_ended`).
The contract is in `api/routes_translation.py`, `translation/app.py` and `realtime/translation/session.py`.

`./run-local.sh` starts the service on 127.0.0.1:8001 with the API. With `.env.example`'s
`TRANSLATION_BACKEND=simulated` it replays a scripted bail hearing in the chosen language, word by word, once audio
arrives: no Azure needed. The web app connects to `NEXT_PUBLIC_TRANSLATION_WS_URL=ws://127.0.0.1:8001/translation/ws`.

```bash
# .env: TRANSLATION_BACKEND=simulated, and LIVE_TRANSLATION=true (or switch the flag on in Admin > Feature flags)
./run-local.sh
# or the service alone:
.venv/bin/python -m uvicorn transcribe_api.translation.app:create_app --factory --host 127.0.0.1 --port 8001
```

The service checks tickets with `APP_JWT_SIGNING_KEY`, so it and the API need the same one: `run-local.sh` gives
both a key for the run when `.env` has none. If you start them separately, put a key in `.env`.

Real Speech locally: `TRANSLATION_BACKEND=azure` with a key-enabled Speech account's `AZURE_SPEECH_KEY` and
`AZURE_SPEECH_REGION` (the universal v2 endpoint of that region is used, for continuous language identification).
Deployed, the service reaches Speech at `AZURE_SPEECH_ENDPOINT` with the workload identity; a key is never mounted.

Limits: Azure has no real-time recognition for Kurdish Sorani, so a Sorani session translates English speech into
Sorani and captures no Sorani speech. A ticket's single use is remembered in the service's memory, so the chart
runs one translation replica.

## Telemetry

Logging, tracing and metrics come from [hmcts-otel](https://github.com/hmcts/hmcts-otel), set up once per
process by `runtime/telemetry.py`: logs are JSON and redacted (emails, tokens, appeal references, recording upload
file names), every request gets an `X-Request-Id`, and health probes are not traced.

- `APPLICATIONINSIGHTS_CONNECTION_STRING` exports to Application Insights; unset, telemetry goes to stdout only.
  Deployed, it is mounted from Key Vault (`AppInsightsConnectionString`) for the API and the worker.
- `OTEL_SERVICE_NAME` is `transcribe-api` for the API, `transcribe-api-worker` for the worker and `transcribe-api-translation` for the live translation service.
- There is no Sentry: errors go to Application Insights. `SENTRY_DSN` is ignored.
- The base image's `/opt/otel` distro is kept off `PYTHONPATH` (Dockerfile), so Azure Monitor is configured once.

## Recording length and size limits (DIAAT-408)

Recordings of up to 20 hours are accepted when both system feature flags below are on; otherwise the limit is 240 minutes
(Azure batch transcription with diarization fails a file over that, so a longer recording is cut into parts, each its own Azure
job, and merged). Every upload has its length read from the file header first, so an over-long or unreadable file is refused
within seconds, whatever the flag. With `async_upload_preparation` on, `POST /uploads` only stores the original and the worker
converts and submits it, so no request waits on the frontend gateway's 30 s limit.

How it works, the over-240-minute flow, rollout, rollback and operation, infrastructure notes, pilot-tuning constants and the AAT
operator checklist (not yet executed) are in [`docs/long-recordings.md`](docs/long-recordings.md).

| Setting or flag (admin > Feature flags) | Default | Effect |
|---|---|---|
| `MAX_AUDIO_DURATION_SECONDS` | 72000 (20 h) | Longest recording, as decoded. In full only with both flags on; otherwise `min(this, 14400)`. |
| `MAX_UPLOAD_BYTES` | 1 GiB | Backstop on one upload (413 above it). **transcribe-web reads the same figure from its own `MAX_UPLOAD_BYTES` environment variable: set both to the same value.** |
| `async_upload_preparation` | `ASYNC_UPLOAD_PREPARATION=false` | `POST /uploads` stores the original and answers at once; the worker converts it and submits the job. Required for recordings over 240 minutes. |
| `long_recordings_enabled` | `LONG_RECORDINGS_ENABLED=false` | Recordings over 240 minutes, up to `MAX_AUDIO_DURATION_SECONDS`. Has no effect unless `async_upload_preparation` is also on: the admin list then shows it with `in_effect` false. |
| `multi_day_hearings` | `MULTI_DAY_HEARINGS=false` | DIAAT-428: `POST /jobs` with `hearing_id` adds a recording day to a hearing, `DELETE /jobs/{id}` deletes one day of several, `PATCH /jobs/{id}/hearing-date` changes a day's date. |
| `transcript_announcements` | `TRANSCRIPT_ANNOUNCEMENTS=false` | DIAAT-458: automated announcements in a hearing transcript (the message a conferencing platform repeats while people wait) are recognised when the transcript is read. Each section of them is marked (`kind`), comes with each time it was heard instead of its words, and is left out of the accuracy figures; `PATCH /jobs/{id}/segments/{segment}/kind` marks a section either way. The wordings recognised are `KNOWN_WORDINGS` in `stt/announcements.py`. Off, transcripts are returned as before, except where one was edited while it was on: a section divided round an announcement stays divided (no words are lost), and an announcement keeps the speaker name it had if that speaker was renamed throughout. |
| `feedback_reports` | `FEEDBACK_REPORTS=false` | DIAAT-461: `POST /api/feedback` accepts a problem, an idea or praise from any signed-in user, a problem or an idea with a screen recording of up to 5 minutes, and the web app shows its links to the form. Each report is kept in the table `feedback_report`, its recording as `feedback/<report id>.webm` (or `.mp4`) in the audio container, and a SystemAdministrator reads them in Admin (`GET /api/admin/feedback`, `feedback.read`). Its audit row has the report's kind, whether the sender can carry on, whether a recording came with it (and its length and whether it has a voice, as the browser gives them), the hearing and day it names and how many failed calls it lists. Its description and recording are never logged or audited. |
| `redesign` | `REDESIGN=false` | DIAAT-547: the one redesign switch, the only redesign flag an administrator sets (Admin > Feature flags, or `PUT /api/admin/feature-flags/redesign`; audited). **It is the rollout and the rollback.** On: everyone gets the redesigned app. Off: everyone gets the app as it was before the redesign, and nothing saved is deleted. It is a switch for non-production environments and pilots until the product owner agrees the redesign may go live. The 15 redesign flags below follow it and are not settable: a `PUT` of one is refused as an unknown flag, and none is in the admin list. `GET /api/flags` still sends each as an effective value. |
| the nine page flags | none | DIAAT-547: `redesign_shell`, `redesign_front_door`, `redesign_hearings`, `redesign_today`, `redesign_add_recording`, `redesign_new_hearing`, `redesign_manage`, `hearing_workspace`, `templates_redesign`. Each equals `redesign`, nothing else: no setting, no stored value (a stored row is ignored). The web app reads them from `GET /api/flags`. Through `templates_redesign` the redesign also changes the template API rules: draft saves are kept whatever their problems, and only a Draft can be deleted (other stages get a 400). |
| `hearing_records` (setting, not in the admin list) | `HEARING_RECORDS=false` | DIAAT-547 (D30): keeps a judge's notes, answers and, later, decision with the hearing instead of for 24 hours. It guards the create and edit routes, the link of a dictation, the workspace save and the submission `hearing_id`. **It must not hold real judge notes in shared environments until `backend-18` (hearing delete) lands.** `POST` and `PATCH /api/hearing-records` (New hearing: a hearing made before it has a recording, durable, idempotent, pinned to a template version) answer 404 `hearing_records_off` without it; `GET /api/hearing-records/last-template` too; `GET` of a hearing works either way. `PUT /api/hearing-records/{id}/dictations/{id}` (link a dictation, a judge's confirm: never automatic) and a submission with a `hearing_id` answer 404 `hearing_records_off` without it; the matching `DELETE` (unlink) works either way. `GET` and `PUT /api/hearing-records/{id}/workspace` (a hearing's notes, My notes and Details answers, kept for good, not 24 hours) answer 404 `hearing_records_off` without it; the matching `DELETE` (clear) works either way. `POST /api/hearing-records/matches` with `{case_reference, exclude_hearing}` as an `application/octet-stream` JSON body (match suggestions: up to ten of the caller's own hearings in the active jurisdiction with the same normalised case reference, read-only, never a merge) answers 404 `hearing_records_off` without it. A hearing made there takes its first recording without `multi_day_hearings`, whatever this flag says. **Retention guard (D38):** it has no effect unless `ENVIRONMENT` is `local`, `dev`, `test`, `preview` or `aat`, or `HEARING_RETENTION_AGREED=true` is also set. Any other environment name (`prod`, `ithc`, `perftest`, `demo`, ...) and an `ENVIRONMENT` that was never set count as production. `HEARING_RETENTION_AGREED` is deployment configuration only (no admin switch): set it only once the retention rule for notes, decisions and exports has been agreed. `GET /api/flags` reports the guarded value. Per environment: it is on only when this setting is true **and** `redesign` is on, so `redesign` off is the pre-redesign app in full; a stored value of it is ignored. Signed off by: information governance, the DPO and a judicial lead agreeing the retention rule (D38). |
| `union_roles` (setting, not in the admin list) | `UNION_ROLES=false` | DIAAT-547 (D1): with it on, a person with several roles in a jurisdiction has the permissions of all of them at once, and audit rows record the set. It changes who may do what, and is read by authorisation, sessions, token_auth, the session routes, the dependencies and the audit. Do not turn it on until security has confirmed `docs/authz-union-roles.md` and the web units that retire the role chooser have shipped (the API ignores the role sent to `PUT /me/context`). Off: one role per request, as before. Per environment: it is on only when this setting is true **and** `redesign` is on, so `redesign` off is the pre-redesign app in full; a stored value of it is ignored. Signed off by: security, confirming `docs/authz-union-roles.md` (D1). |
| `hearing_draft_routes` (setting, not in the admin list) | `HEARING_DRAFT_ROUTES=false` | DIAAT-547 (D34): the live-draft and submission routes (`/api/live-draft`, `/api/live-transcription/submission`) are open to a Judge when dictation is off, under the `hearing.own` permission. Off: they refuse with `dictation_disabled` as before (DIAAT-388). Turning it on in production lets recording-only judges use Submit hearing (a Word file written to blob storage): a product decision. See `docs/authz-permissions.md`. Per environment: it is on only when this setting is true **and** `redesign` is on, so `redesign` off is the pre-redesign app in full; a stored value of it is ignored. Signed off by: the product owner (a permission change, D34). |
| `transcript_export` (setting, not in the admin list) | `TRANSCRIPT_EXPORT=false` | DIAAT-547 (D8): a hearing's transcript can be exported. `GET /api/v1/hearings/{id}/transcript-export` (Word or plain text) answers 404 `transcript_export_off` while it is off; while it is on, each export writes one `transcript.export` audit row (who, which hearing and days, format and outcome; never the reference or any text). Per environment: it is on only when this setting is true **and** `redesign` is on, so `redesign` off is the pre-redesign app in full; a stored value of it is ignored. Signed off by: information governance (D8). |
| `decision_tab` (setting, not in the admin list) | `DECISION_TAB=false` | DIAAT-547 (D33): the workspace shows the Decision tab and the Issued step. The API reads it too: every decision route answers 404 `decision_tab_off` while it is off, and the hearing list and summary leave stored decisions out unless it and `hearing_records` are both on. The web app reads it from `GET /api/flags`. Per environment: it is on only when this setting is true **and** `redesign` is on, so `redesign` off is the pre-redesign app in full; a stored value of it is ignored. Signed off by: the DIAAT-538 contract being agreed (D33). |
| `template_versioning` (setting, not in the admin list) | `TEMPLATE_VERSIONING=false` | DIAAT-563 (D32, provisional): changing a Live template makes a new version in draft; judges keep the live version until the new one has been tested and signed off. The web app reads it from `GET /api/flags`. Per environment: it is on only when this setting is true **and** `redesign` is on, so `redesign` off is the pre-redesign app in full; a stored value of it is ignored. Signed off by: the product owner, once the provisional version rules (D32) are agreed. |
| `HEARING_RETENTION_AGREED` | false | D38: set to true only once the retention rule for notes, decisions and exports exists. Without it `hearing_records` does nothing in any environment but `local`, `dev`, `test`, `preview` and `aat`. |
| `hearing_assistant` | `HEARING_ASSISTANT=false` | DIAAT-531: `POST /api/v1/hearings/{id}/ask` answers a Judge's question about one of their hearings from its transcript, as they see it, streaming the answer as newline-delimited JSON with the passages it cites. The question goes to the gpt-4o deployment without Langfuse; up to 20 questions an hour and 100 a day for each Judge, whichever hearings they ask about, counted in the table `rate_limit_count` so that every copy of the API counts together; every question counts, even one refused or not answered. Each ask is a `transcript.view` of the hearing with `via` `ask`. DIAAT-536: `GET /api/v1/ask/speech-token` gives a Judge the speech token dictation uses, whether or not dictation is on, to ask by voice. Switch `feedback_reports` on with it: DIAAT-537's "Report a problem" under an answer sends through `POST /api/feedback`, and the web app hides it while that flag is off. |
| `live_translation` | `LIVE_TRANSLATION=false` | DIAAT-573: a Judge (`translation.use`) can start a live translation of a hearing: `POST /api/translation/sessions` returns a single-use ticket for the translation service's WebSocket (it and `GET /api/translation/languages` answer 403 `translation_disabled` while the flag is off); the service also refuses while the flag is off and ends a session in progress within 30 seconds of it going off. See "Live translation (local)". |
| `FEEDBACK_RETENTION_DAYS` | 30 | DIAAT-461: how many days a feedback report and its recording are kept (1 to 365). Every hour the worker deletes older reports, and any recording under `feedback/` older than that; Admin lists none past it, deleted or not. The API and the worker each read it: set it the same for both. |

The effective limit is what `GET /api/flags` returns as `max_recording_seconds`. Turning either flag off needs no deploy and
fails no job except one over 240 minutes that is still waiting to be prepared (the limit is 240 minutes unless both flags are on).

How far a job has got (DIAAT-435): every job (`GET /jobs`, `GET /jobs/{id}`) and every day of a hearing (`GET /hearings`,
`GET /hearings/{id}`) carries `progress`: `stage` (`queued`, `preparing`, `transcribing`, `assembling`, `completed` or `failed`),
`parts_total`, `parts_done` and `submitted_at`. How each is derived is in
[`docs/long-recordings.md`](docs/long-recordings.md#progress-diaat-435).

Transcripts (DIAAT-457): a transcript can be megabytes, so only `GET /jobs/{id}` and `GET /hearings/{id}` return one.
`GET /jobs` and `GET /hearings` return no transcript and do not read one from the database. `GET /hearings/{id}` returns
every day's transcript, only one day's with `?day=<job_id>`, or none with `?transcripts=false`: the hearing page asks
for none, then for the transcript of the day it shows with `GET /jobs/{id}`.

Recording names (DIAAT-459): HMCTS's hearing recorders name a file as the Hearing Recording Service reads it, ending
`_<yyyy-MM-dd-HH.mm.ss.SSS>-UTC_<n>` before the extension (`domain/recording_names.py`). For such a name every job and
every day of a hearing carries `recording_started_at` (UTC) and `recording_file_index` (`n`, from 0); for any other name,
both are null. A hearing's days are ordered by `hearing_date`, then by that start time (the upload time when the name
gives none), then by `recording_file_index`. Each day carries `hearing_day_number` (its date's place among the hearing's
dates), `recording_number` and `recordings_on_day` (its place among that date's recordings); `day_number` is still its
place among all the hearing's recordings. A recording submitted with no `hearing_date` is dated as its name says, in
London, else today.

Case references (DIAAT-459): the judge types a hearing's case reference at upload (transcribe-web prefills it from the
file name, and checks it) and can change it with `PATCH /hearings/{id}/case-reference`, whether `multi_day_hearings` is
on or off. The PATCH takes one line of 1 to 200 characters once the spaces at its ends are trimmed. `POST /jobs` keeps
only its 4 KB limit on the metadata, so a transcribe-web from before this change still uploads while the two deploy.
The change is audited as `hearing.edit` with `kind` `case_reference` (a refusal too), never the reference itself, and
the hearing's history items carry that `kind` (`hearing_date` or `case_reference`). A reference stored before a judge
could type one is a recording's file name without its extension, each `_` a `/`. Where a hearing's (or a job's) stored
reference is exactly that for one of its recordings, and that name is a recorder's, `GET /hearings`,
`GET /hearings/{id}`, `GET /jobs` and `GET /jobs/{id}` show the case number in the name instead, digits and a year
(19xx or 20xx) written `1234567/2024`; nothing stored changes.

Idempotency keys (DIAAT-460): `POST /jobs` takes an `idempotency_key` of 1 to 256 characters with no NUL character (422
otherwise), and answers a second submit with the same key from the same user with the job the first made.
`GET /jobs?idempotency_key=<key>` lists only the caller's job with that key, as transcribe-web asks when an upload's
answer never reached the browser; a job whose key was released when it failed is not found. Every job (`GET /jobs`,
`GET /jobs/{id}`) and every day of `GET /hearings/{id}` carries its `idempotency_key`, null if it has none, so a client
can tell the filter was applied: an API from before DIAAT-460 ignores it and lists every job.

## Database migrations

One Alembic history in `alembic/`. Its first revision, `0001_baseline`, replaced
the two histories inherited from the dictation and recording services. Deployed
environments set `RUN_MIGRATIONS=true`, and the API runs `upgrade head` at
startup under a Postgres advisory lock (`runtime/migrations.py`), so the pods
starting together migrate one at a time.

After changing a model, generate a revision against an up-to-date database:

```bash
DATABASE_CONNECTION_STRING=postgresql://... .venv/bin/alembic revision --autogenerate -m "describe the change"
```

Check that the history still matches the models against a throwaway Postgres:

```bash
TEST_POSTGRES_URL=postgresql://... .venv/bin/python -m pytest tests/unit/test_migrations.py
```

Existing courtstranscribe and batch-audio-transcription databases are not on
this history yet; moving them over needs a schema comparison and
`alembic stamp 0001`.

The order to release the redesign's migrations (0028 to 0032), the one command to run after 0029 and the flags that stay
off are in [`docs/release-checklist-diaat-547.md`](docs/release-checklist-diaat-547.md).

## Tests

```bash
.venv/bin/python -m pytest tests -q
```

The "Postgres tests" GitHub Actions job runs `tests/unit` with Postgres and Azurite and fails when line coverage of
`transcribe_api` is below 90% (DIAAT-409). It also measures branch coverage (`--cov-branch`, on that job's command
only); the gate is on lines. The step that draws the coverage badge is the gate (`--fail-below-target`), so the two
cannot disagree. Both use the line counts in `coverage-unit.xml`: its `line-rate` is rounded to four figures, and reads
89.995% as 90%. The job summary shows lines and branches, and `coverage-unit.xml` is kept with the run.
Jenkins measures the same suite without Postgres or branches, for Sonar.

### Badges

The badges at the top show master's figures: unit line coverage from the "Postgres tests" job on each push to master,
and the mutation score from the nightly "Mutation tests" run. Each links to its workflow's runs. They are whole
percentages, rounded down, green at or above the target (90% coverage, 70% mutation score) and amber below.
`.github/scripts/coverage_badges.py` draws them, and the workflows commit them to the `badges` branch, which holds
nothing else. GitHub can show a badge up to about five minutes after it changes.

### Mutation testing

mutmut changes `src/` in small ways (mutants) and checks that a test in `tests/unit` fails for each one; the score is
the share it catches. The "Mutation tests" GitHub Actions workflow runs it on weekday nights, or by hand. A full run
takes over six hours on four cores, longer than a GitHub job may run, so five jobs share the modules (`api`, `documents`,
`domain` with the top-level modules, `runtime`, `stt`). A last job adds them up with `.github/scripts/mutation_score.py`
and fails when the score is below `MUTATION_SCORE_FLOOR` in the workflow, a mutant went unchecked, or a module has no
job or more than one, which it checks mutant by mutant, by name. The floor is raised as tests are added; DIAAT-409's
target is 70%. The job summary shows each job's score and names any module at fault, and each job keeps the names of
the mutants it did not catch.

```bash
uv sync --group mutation
uv run mutmut run            # on a Mac, see below
uv run mutmut results        # the surviving mutants
uv run mutmut show <name>    # one mutant's change
```

mutmut forks a process per mutant run. On a Mac, set `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES` and
`PGGSSENCMODE=disable`: macOS aborts a forked process that touches Objective-C or Kerberos (which libpq tries before
connecting to Postgres), and each abort leaves a "Python quit unexpectedly" report. mutmut first runs the selected tests
without mutants, and stops if any fails (on a Mac, Homebrew's ffmpeg has no libvorbis, so the two `.ogg` probe tests
do). Given a job's patterns, it runs their tests in an order set by Python's hash seed, so a test that depends on
state another test left behind fails only on some nights. Each job sets `PYTHONHASHSEED` to the run's number, which a
re-run keeps. To replay a night's order, check out that night's commit and delete `mutants/` (mutmut copies over an
old one, so deleted tests stay in it). Then run `PYTHONHASHSEED=<run number> uv run mutmut run` with the job's patterns
from the workflow, each quoted. Without patterns, mutmut runs `tests/unit/` in file order.
The Azurite tests are left out (`-m "not azurite"` in
`[tool.mutmut]`): they need Docker, and the in-memory store runs the same storage contract.
`tests/unit/test_source_has_no_test_only_code.py` is left out too (`--ignore`): its tests read `src/` as text, and
mutmut's copy holds each function once per mutant, so their line counts cannot match. No mutant changes that text, so
those tests could not catch one anyway.

A surviving mutant that changes nothing a caller could see is marked on its line, with the reason:
`# pragma: no mutate, <reason>`.

Tests can use the Speech stub as Azure Speech (`tests/unit/speech_stubs.py`): the `speech_stub` fixture runs it
in the test process, and `speech_stub_server` serves it over HTTP on localhost (those tests are marked
`speech_stub`). `tests/unit/test_speech_contract.py` also runs on real Azure Speech when
`TEST_AZURE_SPEECH_ENDPOINT` and `TEST_AZURE_SPEECH_AUDIO_URL` are set (see the file).

## Outstanding

- Settings are still two modules (`settings_recording`, `settings_dictation`).
- `passlib` pins Python `<3.13` (it imports the removed stdlib `crypt`).
  Replacing it with direct `bcrypt` calls unlocks 3.13+.
