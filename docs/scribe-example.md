# Example: a hospital scribe under mandate

[Version française](scribe-example.fr.md)

[`examples/scribe_consultation.py`](../examples/scribe_consultation.py) plays, on your
machine, what happens when a hospital lets an AI scribe help in consultations. The
hospital, its committee, the doctor, the scribe and the patient record are all made up.

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/scribe_consultation.py   # prints every answer, ends with "OK"
```

Three AMR servers share one throw-away registry. Each sees only the tools of its role:

- the **principal**, the person the committee designated, who signs and withdraws;
- the **scribe**, the agent;
- the **record system**, which receives the note and files it.

## What the run shows

1. **The scribe cannot authorize itself.** It asks for its own mandate and is refused
   (`root_mandate_needs_principal`): an agent can only act under a mandate someone gave it.
2. **The principal signs the mandate.** It registers its key once, then signs a mandate
   that records the committee decision (body, title, date, reference, who it designates)
   and, one line each, the pieces behind the authorization: the entry in the record of
   processing and the impact assessment (data protection officer), the security opinion
   (security officer) and the usage charter; the committee validation is the decision
   itself.
   The scribe may transcribe, draft the note, draft the letter, and file the note. It may
   never prescribe, diagnose, code, export or delete a record, send a letter, write to a
   patient, or create another agent. Filing a note is in a risk class: its authorization
   lasts 30 seconds and the record system must re-check it with the registry.
3. **Before each act, the scribe asks for an authorization.** Granted for transcribing
   and drafting. Refused for a prescription, a coding proposal and an export (forbidden),
   and for reading the record (not in the mandate).
4. **Filing the note a doctor validated.** The scribe asks for an authorization whose
   details carry who validated the note and the SHA-256 of the validated text. The
   record system does not take these details from the scribe: it rebuilds them from what
   it knows itself, the doctor logged in to its session and the text it received, and
   asks the registry: accepted. If the text it received has one word changed, the
   fingerprint no longer matches: refused (`action_mismatch`). In the script, the logged-in
   doctor and the received text are written by hand; in real life they come from the
   record system itself. The scribe then declares the filing in
   the log, with the authorization it used, and the record system leaves its own receipt
   (`record_action_receipt`): it filed the note, with the SHA-256 of the text it received.
5. **The principal withdraws the mandate**, with its signature. The scribe gets no new
   authorization, and the record system refuses an authorization issued before the
   withdrawal (`mandate_status_revoked`). It records that refusal, and why, in a receipt.
6. **The proof.** `get_proof` returns the mandate, the committee decision, the
   scribe's declaration and the withdrawal, and checks that the action chain, the
   principal's signature of the mandate and its signature of the withdrawal verify. For
   each action it shows three separate lines: the authorization the registry gave, the
   scribe's declaration and the record system's receipt, and which one is missing. For
   the filed note, none is missing; for the transcription refused after the withdrawal,
   the scribe's declaration is missing.

The test suite runs the example (`tests/test_scribe_example.py`).

## When a scribe's mandate stops nothing yet

Some scribes are separate from the patient record: they write a text, and the doctor
reads it and puts it in the record. Nothing else receives what the scribe produces, so no
system is there to ask for an authorization, and to refuse without one. A mandate for
such a tool can still record, as the principal declares it, who decided what it may do. It
stops nothing: the registry answers when it is asked, and nothing obliges the tool to ask.

It can start to stop something when the tool itself reaches another system, for example
when:

- it looks something up in the patient record. Reading counts: in the run,
  the registry refuses `patient_record.read`, because this example's mandate does not
  list it;
- it files its note itself (`note.file` in the run);
- it sends a letter, or writes to a patient (forbidden in the run).

From then on, the system that receives the act can require the authorization before it
lets the act through, as the record system does in step 4. A system that accepts
everything is protected by no registry
([`docs/receiver-gate.md`](receiver-gate.md) shows how to require it).

One question sorts the two cases: does the tool act in another system, or does a person
carry the tool's text there? This is a rule of practice, not a rule of law. It says nothing
about the other duties that apply to the tool, with or without a mandate.

## What the example does not show

- It is not a real scribe and not a real patient record: no consultation is transcribed,
  no record is touched, no medical data is used.
- The registry writes down the validator the scribe declares. It does not authenticate
  that doctor. The record system is the one that compares the validator and the text
  with what it knows (who is logged in, which text it receives).
- The registry records the committee decision and the pieces behind the authorization
  as the principal declares them. It does not check that they exist, who issued them or
  what they say.
- The log holds what the scribe declares it did. It is a declaration, not a proof that
  the act took place.
- The receipt holds what the record system declares it did. It is not signed, and it
  does not prove the content: it is a second voice next to the scribe's, nothing more.
- AMR does not make a hospital compliant with any text, and this is not legal advice.
