gate: not-signed-off

# Ask about this hearing: the governance gate (DIAAT-547, D14, D15)

This file records what has to be decided, and by whom, before "Ask about this hearing" (the feature flag
`hearing_assistant`) can answer anything for a judge. **It records the gate. It does not supply the sign-off.** Every
Owner and Status cell below is `TODO(owner)` because nobody has been named or has signed. Nothing in this file is a
decision, an approval or legal text, and nobody should read it as one.

The first line of this file is `gate: not-signed-off` or `gate: signed-off`. It is read by
`tests/unit/test_ask_governance_gate.py`. It may change to `gate: signed-off` only in a commit where rows 1 to 4 below
carry a name, the status `Signed off`, a date and evidence, so that a reviewer sees the change.

## The rule

**`hearing_assistant` is not switched on for anyone with real hearings until rows 1 to 4 are signed**, and rows 5 to 13
are answered.

The epic planned this gate for before the work started (S-8.0). The feature was built first, on `master` (DIAAT-531, 533
to 537), so the gate is now on switching it on. `POST /api/v1/hearings/{id}/ask` answers from the hearing's transcript
when the flag is on, and the redesign shows that same feature beside a hearing.

The flag is off by default in code and settings, and no chart, compose file or workflow sets it
(`tests/unit/test_ask_gate.py`, `tests/unit/test_ask_governance_gate.py`). **Nothing in the code stops a System
administrator from switching it on in Admin > Feature flags**: the sign-off is theirs to check first.

If anyone runs a spike before sign-off, it runs outside production, on synthetic hearings only, and with no judicial
data (D14).

## What "signed off" looks like in the table

For a row to count as signed, its Owner cell names a role or a person (not `TODO(owner)`), Status is exactly
`Signed off`, Date is `YYYY-MM-DD`, and Evidence says where the record is (a document title or a ticket key; not empty,
not `None`, not `TODO(owner)`). The people who sign are judicial office holders, information governance and the data
protection officer; an engineer or an agent cannot.

## The decisions

| Decision | Owner | Status | Date | Evidence |
|---|---|---|---|---|
| 1. Use of AI with judicial office holders: whether and on what terms | TODO(owner) | TODO(owner) | - | None |
| 2. The data protection impact assessment (DPIA) | TODO(owner) | TODO(owner) | - | None |
| 3. Where the model runs | TODO(owner) | TODO(owner) | - | None |
| 4. What data it may see: transcript, notes, Details; hearings with hidden party names (D12) | TODO(owner) | TODO(owner) | - | None |
| 5. Whether conversations are kept and for how long (the default is none beyond browser memory, D38) | TODO(owner) | TODO(owner) | - | None |
| 6. Audit logging of asking (DIAAT-286) | TODO(owner) | TODO(owner) | - | None |
| 7. Hidden party names | TODO(owner) | TODO(owner) | - | None |
| 8. How answer quality is measured and the launch bar: the evaluation set, with a judicial lead (S-8.5) | TODO(owner) | TODO(owner) | - | None |
| 9. The model and Langfuse path (DIAAT-379 and 380, which exist and are not linked to this work), and the rule that no question or answer text reaches shared telemetry (DIAAT-298) | TODO(owner) | TODO(owner) | - | None |
| 10. Voice: the speech-token permission for recording-only judges, and the wording when the microphone is blocked (DIAAT-531 Q7 and Q10) | TODO(owner) | TODO(owner) | - | None |
| 11. The rate limit and the cost cap (DIAAT-531 Q8) | TODO(owner) | TODO(owner) | - | None |
| 12. Where "Report a problem" goes and who reads it (DIAAT-531 Q9, DIAAT-461, D13) | TODO(owner) | TODO(owner) | - | None |
| 13. Retrieval for long and multi-day hearings (DIAAT-531 Q11; the prototype lists multi-day as Later) | TODO(owner) | TODO(owner) | - | None |

## Notes

* Rows 1 to 4 are the gate. They map to the S-8.0 outputs: AI use with judicial office holders, the DPIA, model
  location and the data the model may see. Row 4 also covers hidden party names; row 7 keeps that decision visible on
  its own, because today nothing hides party names (D12) and no copy about it is shipped.
* Row 5 sits under D38: no production storage of Ask conversations before a retention rule is agreed.
* There is no Jira work item for this gate (DIAAT-531 holds the questions only). Raising one is a person's task (D45:
  no Jira writes were made).
* Nothing here names an email address, a team or a person. Owners are for the people above to fill in.
