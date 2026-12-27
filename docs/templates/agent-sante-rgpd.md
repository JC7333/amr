# Template `agent-sante-rgpd`: healthcare practice assistant

A ready-made, machine-readable perimeter for an AI agent working in a medical practice
or a health facility. It fills in the perimeter arguments of `create_mandate`; the token
issuer then enforces it like any other structured perimeter.

| The agent may | The agent may never |
|---|---|
| read the patient record (`patient_record.read`) | prescribe (`prescription`, and every sub-type) |
| read, propose and book appointments in the practice schedule | diagnose (`diagnosis`) or rank patients by urgency (`triage`) |
| draft letters (`letter.draft`) | write to, export or delete the record |
| draft patient messages (`patient_message.draft`) | send a letter or a patient message itself |
| order supplies, 100 EUR per order at most (`supplies.order`) | create a sub-agent (`agent.create`; delegation is off) |

Anything not listed on the left is refused (`not_allowed`). The principal may set a
lower ceiling than 100 EUR, never a higher one. The mandate records the template it was
built from in its metadata (`template_id`, `template_version`, `template_digest`), shown
in the Proof Pack. That metadata is a label: like other mandate metadata (except
`organ_decision`, below) it is not sealed into the chain hash. What is sealed, and enforced, is the perimeter itself.

## When this mandate stops something

The registry answers when it is asked; it does not watch the agent. A mandate built from
this template stops an act only where something requires the token before letting it
through: first of all the system that receives the act (the patient record that is read,
the schedule that is booked, the supplier that is ordered from). A check on the agent's
side ([`docs/mcp-gateway.md`](../mcp-gateway.md)) can block a call too; it does not
replace the receiver's. A tool that only writes a text, which a person then reads and
carries into the record, reaches no such system: for that tool the mandate records, as
the principal declares it, who decided what it may do, and stops nothing.
[`docs/scribe-example.md`](../scribe-example.md), section "When a scribe's mandate stops
nothing yet", gives the question that sorts the two cases.

## Provisional baseline and minimum thresholds

This template is a **provisional** sector baseline. The code records who holds it and
whether the sector has taken it over (`stewardship` in the JSON below):

- status: `provisional`, held by the mandatia registry (mandatia.eu) until a body of the
  health sector takes it over;
- practitioner reviewers: none recorded. The list stays empty until a real review is
  recorded; no name is filled in for one.

The stewardship block is part of the template's canonical form, so it is covered by
`template_digest`, and `create_mandate_kwargs()` copies the status into the mandate
metadata as `template_status`. Like the other `template_*` keys, it is a label, not
sealed into the chain hash.

The template sets a minimum threshold per risk class, with the risk-class mechanism the
code already has (`risk_classes` of the perimeter, sealed in the mandate):

| Class | Actions | Token lifetime at most | Registry re-check |
|---|---|---|---|
| `irreversible` | `supplies.order` | 30 seconds | yes (`amr_registry_check`, see `check_action_token`) |

A mandate built from the template may tighten a threshold, never loosen it:

```python
template.create_mandate_kwargs(risk_classes=[
    # same class, shorter window: accepted
    {"name": "irreversible", "actions": ["supplies.order"], "max_token_seconds": 10,
     "registry_check": True},
    # new class: added
    {"name": "booking", "actions": ["appointment.book"], "max_token_seconds": 60},
])
```

A class with the name of a template class that allows a longer lifetime, leaves out an
action the template class reaches, or drops `registry_check` is refused with a
`ValueError` that says which threshold would be loosened. Template classes that are not
named are kept as they are. This check is in `create_mandate_kwargs`: a principal who
calls `create_mandate` directly, without the template, is not bound by it, and the
`template_*` metadata is then only what the caller declares.

## Who signs the mandate

This is a rule of practice, not a rule of law, and the registry does not enforce it. At
a facility, the mandate is given in the name of the facility (`principal_id`, for
example `org:hopital-exemple` or its `did:web`) and signed by the person who runs, for
the facility, the work the agent touches: most often the director, or a head of
department to whom that power was delegated. Not the technical team: it checks
afterwards that nothing goes beyond the mandate. Not the data protection officer: their
written opinion is one of the pieces behind the authorization (next section; `kind` is
free text, for example `kind="dpo_opinion"`). Not the physician who validates the
agent's work: they are named among the persons the body's decision designates
(`authorized_personnel`).

What the registry checks: that a principal signature matches the key registered for
`principal_id` (`docs/principal-signature-spec.md`; for an ordinary `principal_id`, the
first key registered wins). What it does not check: that the person holding that key may
bind the facility, or that a delegation exists. A facility that wants the delegation to
be seen lists it as a piece (for example `kind="delegation_of_signature"`, held by the
director). A principal that has registered no key, on a registry where
`AMR_REQUIRE_PRINCIPAL_SIGNATURE` is off (the default), can register a mandate with no
signature at all: the registry then records it as the caller declares it. Once a key is
registered for `principal_id`, every mandate in its name must carry its signature (one
exception, written as a limit in `docs/principal-signature-spec.md`, section "Race": an
unsigned mandate whose creation started just before the key registration can still be
stored, and `get_proof` then flags it).

## Decision of a body (organ decision)

In a facility, an agent is often authorized by a body (an AI or digital strategy
committee) for predefined actions and designated staff. The mandate can record that
decision, so that whoever receives the agent sees who decided, when, and for whom:

```python
from amr.models.organ_decision import OrganDecision

decision = OrganDecision(
    body="Digital strategy committee",
    title="Use of the scheduling assistant in the outpatient department",
    decided_on="2026-10-01",
    reference="CSN-2026-14",  # optional
    authorized_personnel=("Head of outpatient department", "Care coordinator"),
)
template.create_mandate_kwargs(organ_decision=decision)
```

The decision goes in the mandate metadata under the reserved key `organ_decision`
(compact canonical JSON). `create_mandate` checks its form (date `YYYY-MM-DD`, not
after the registry's UTC date; at least one designated person or role) and seals it into
the chain hash; a principal signature covers it, since it signs the metadata.
`verify_mandate` and `get_proof` return it as `organ_decision`. The predefined actions
are the allowed actions: `create_mandate` accepts a decision only with a closed list (no
`*` pattern), and anything else is refused at token issuance. A decision is recorded on
a root mandate only (`organ_decision_on_sub_mandate` otherwise). A practice without such
a body leaves the decision out; the mandate and its hash are then unchanged.

## Pieces behind the authorization (supporting documents)

In a facility, the authorization of a tool usually rests on several pieces, each with
its own holder. The mandate can list them, one line per piece, so that whoever receives
the agent sees what the authorization rests on:

```python
from amr.models.supporting_documents import SupportingDocument

pieces = (
    SupportingDocument(kind="record_of_processing", holder="Data protection officer",
                       title="Entry for the scheduling assistant", dated="2026-09-02"),
    SupportingDocument(kind="impact_assessment", holder="Data protection officer",
                       title="Impact assessment of the scheduling assistant",
                       dated="2026-09-10", reference="DPIA-2026-07"),  # reference optional
    SupportingDocument(kind="security_opinion", holder="Security officer",
                       title="Security opinion on the scheduling assistant",
                       dated="2026-09-18"),
    SupportingDocument(kind="usage_charter", holder="Digital governance body",
                       title="Charter for the use of AI tools", dated="2026-06-30"),
)
template.create_mandate_kwargs(organ_decision=decision, supporting_documents=pieces)
```

The validation of the governance body is the organ decision above. The list goes in the
mandate metadata under the reserved key `supporting_documents` (compact canonical JSON,
pieces in the order given, 1 to 20, no duplicates). `create_mandate` checks their form
(date `YYYY-MM-DD`, not after the registry's UTC date) and seals the list into the chain
hash; a principal signature covers it. The PDF of the mandate shows one line per piece;
`verify_mandate` and `get_proof` return them as `supporting_documents`. A list is recorded
on a root mandate only (`supporting_documents_on_sub_mandate` otherwise). `kind` is free
text (100 characters at most): the names above are examples, not a closed list. Without
pieces, the mandate and its hash are unchanged.

## The HAS and CNIL guide on AI in care, and what a mandate carries

On 27 November 2026 the CNIL published the guide it wrote with the Haute Autorité de
santé (HAS), "IA en contexte de soins : accompagner le bon usage" (version of 18 November
2026). It addresses the facilities and practitioners that deploy AI systems in care. It is
not a law: "Il n'impose pas de nouvelles obligations." It does recall, sheet by sheet, the
obligations that already bind the facility (GDPR, AI Act, Code de la santé publique) and
adds good-practice principles; it does not replace them. It names neither AI agents nor
mandates, and nothing in it asks for a registry of mandates.

Its scope leaves out AI systems "sans lien direct avec la prise en charge du patient ou les
pratiques de soins (organisation du travail, facturation, etc.)". It counts help with
staff schedules or administrative forms outside care, and the writing of reports or the
management of patient flow inside. An agent that uses this whole template reads the
patient record and drafts letters and reports: treat it as inside. For an agent that only
books appointments or orders supplies, the facility decides.

Some of what the guide asks of a facility has a place in a mandate built from this
template. Quotes are in French, as published.

| The guide (sheet, heading) | What the mandate carries | What stays with the facility |
|---|---|---|
| Sheet 1, "Garantir une validation par la gouvernance": "La gouvernance dédiée à l'IA examine et valide chaque SIA avant son déploiement, via un comité pluridisciplinaire dédié à l'IA ou le référent local des SIA." | The committee's decision, its date and the persons it designates (`organ_decision`). A practice with a local referent and no committee leaves it out, or lists the referent's validation as a piece (`supporting_documents`). | The examination itself, the requirements each system meets, the insurance cover. |
| Same heading: the deployment is validated "sur la base d'analyses réalisées par les fonctions compétentes de l'organisation de santé (RSSI, DPO, référent qualité, responsable clinique ou technique concerné, etc.)". | One line per analysis: kind, holder, title, date (`supporting_documents`). | Writing the analyses. The registry does not read them. |
| Sheet 1, "Formaliser et adopter une charte d'utilisation des SIA": the charter "définit les usages approuvés et ceux interdits". | For this one agent, the allowed and forbidden action types, enforced when a token is asked for. The charter is listed as a piece. | The charter, which covers every AI system, the ones nobody validated included. |
| Sheet 1, "Cartographier les SIA": the inventory of the AI systems deployed or planned, updated at least once a year. | Nothing: a mandate describes what one agent may do, not the tool's version, its supplier, its regulatory status or its risk level. | The inventory, with its risk analysis: the guide says the HAS assesses it when it certifies facilities (2027 version of its reference framework, criteria 3.4-05 and 3.4-06). It can cite the `mandate_id` of each agent. |
| Sheet 8, "Adapter le niveau de supervision humaine": "La supervision humaine est systématique." | No token is signed for sending a letter or a patient message (what that stops: section "When this mandate stops something"). By default, a token for a booking or an order asks for no human validation: **the default alone does not meet this sheet**. | The supervision, at the level the guide sets: every result reviewed, or a lighter level that still "prend la forme d'une validation et d'une relecture des résultats d'un SIA". The registry does not watch the agent. |

Sheet 8 also says that, as the law stands, "toute décision entièrement automatisée est
interdite en matière de prise en charge sanitaire", and that a professional reviews the
results before they go into the patient record. A facility that counts its agent inside the
guide's scope organizes that review itself, or requires a declared human validation for
bookings and orders by adding `validation_actions` to the call:

```python
await create_mandate(
    principal_id="org:hopital-exemple",
    agent_id="agent:assistant-rendez-vous",
    # scope, legal_basis_regulation, legal_basis_article, duration_hours as in "Use"
    validation_actions=["appointment.book", "supplies.order"],
    **template.create_mandate_kwargs(organ_decision=decision, supporting_documents=pieces),
)
```

The registry then signs a token for those actions only if the request says who validated
(`validated_by`) and the SHA-256 of what was validated (`validated_content_sha256`). It
records the validator the agent declares and does not check that this person validated
anything, and the same validation can back several tokens. The receiver has to compare
both values with what it knows, and refuse a validation already used if it needs one per
act (`docs/token-issuance-spec.md`, section "Human Validation").

A mandate does not make a facility follow the guide. Source:
[CNIL, page of 27 November 2026](https://www.cnil.fr/fr/ia-en-soins-guide-has-cnil) and
[the guide (PDF, in French)](https://www.cnil.fr/sites/default/files/2026-11/guide_ia_en_contexte_de_soin.pdf),
read on 27 December 2026.

## Publishing the mandate next to the decision

A page on the facility's own site shows where the page comes from, not that the mandate
behind the agent is the one the committee decided. Two steps narrow that gap with what
the registry already does; neither needs a new tool.

1. **Publish the fingerprint next to the decision.** `prepare_mandate_pdf` returns
   `payload_sha256`: the SHA-256 of the exact bytes the principal signs, also printed on
   the mandate PDF, whose attached file `amr-mandate.json` carries those bytes. The
   bytes include `signed_at`, and `create_mandate` accepts it only within
   `AMR_PRINCIPAL_SIGNATURE_MAX_AGE_SECONDS` (900 seconds by default): generate the
   PDF when the principal signs, register the mandate, then publish this value with the
   committee's decision (minutes, decision page). A PDF shown to the committee days
   earlier has another `signed_at`, so another fingerprint. The bytes include the
   metadata, so the fingerprint covers the organ decision and the supporting documents
   above: the committee's decision is bound through `organ_decision`, not because the
   committee saw these bytes. A receiver hashes the `payload` that `get_proof` returns in
   `mandate.principal_signature` (or that a mandate attestation carries when issued with
   `include_principal_payload`), compares it with the published value, and requires
   `principal_signature_valid: true` in the Proof Pack (for an attestation,
   `valid: true` and `principal_signature_rechecked: true` from its verifier). A
   matching fingerprint alone proves nothing: the signature check is what ties the
   stored mandate to those bytes. This needs a mandate the principal signed with its
   Ed25519 key: an unsigned mandate keeps no payload, so there is nothing to compare. A
   facility that signs the PDF with its own certificate instead records it with
   `attach_signed_mandate_pdf`: the Proof Pack then shows the registry's record of
   `payload_sha256` in `pdf_signatures`, with `chain_integrity.pdf_signatures_intact`,
   and who the certificate names (`docs/mandate-pdf-signature-spec.md`); the registry
   vouches for that value, and does not compare the signer with the people entitled to
   act for the facility.
2. **Sign with a key the facility's domain publishes.** The principal is
   `did:web:<facility domain>`, the facility publishes its Ed25519 key at
   `https://<facility domain>/.well-known/did.json`, and the operator sets
   `AMR_DID_WEB_RESOLVE=1`: `register_principal_key` then accepts the key only if that
   document lists it (`docs/principal-signature-spec.md`, section 1 bis). A receiver
   first checks that `principal_id` is exactly `did:web:` followed by the domain of the
   page that published the fingerprint, then requires `did_web_unverified: false`
   (`principal_did_web_unverified: false` from an attestation's verifier). The flag
   alone is not enough: it is `false` for every principal that is not a `did:web`.

What this does not do: the registry never reads the facility's page. It does not check
that the decision exists, that the committee approved this mandate, or that the
published fingerprint is still there. Whoever controls the facility's web server or
domain controls both the page and the published key. A `did:web` key proves control of
the domain when the key was registered, not who inside the facility holds it. Without
step 2, the signature only shows that the bytes were signed by the key registered for
that `principal_id`, not that the key belongs to the facility.

## Naming the agent as its publisher declares it

The publisher of a tool says what the tool can do; the facility says, in the mandate,
what it may do there. When the publisher describes the agent in a published declaration
under a stable identifier (a URL or a URN), the facility can use that identifier as
`agent_id`, so that a receiver can put the two side by side. The facility's page stays
its own, on its domain (previous section), and names the agent by the same identifier.

```python
kwargs = template.create_mandate_kwargs(organ_decision=decision)
await create_mandate(
    principal_id="did:web:hopital-exemple.fr",
    agent_id="https://publisher.example/agents/scheduling-assistant",
    # scope, legal_basis_regulation, legal_basis_article, duration_hours as in "Use"
    **kwargs,
)
```

`agent_id` is free text, 1 to 200 characters: the registry takes the identifier as
written, seals it into the chain hash, and compares it character for character
(`verify_mandate` and `issue_action_token` answer only for that exact `agent_id`; a
trailing slash or another letter case is another agent). The perimeter is the
template's, whatever the declaration says the tool can do: an action the publisher
declares but the mandate forbids, such as `patient_record.write`, is refused at token
issuance (`action_out_of_scope`).

What this does not do: the registry never reads the publisher's declaration. It does not
check that the identifier exists, that it designates this tool, or what the declaration
says. A name alone binds nothing: any caller that knows the identifier and the
`mandate_id` can ask for a token under it. To bind tokens to the agent itself, the
principal also puts the agent's Ed25519 public key in the mandate metadata under
`agent_public_key` (`create_mandate_kwargs(metadata={"agent_public_key": ...})`): every
token then carries it in `cnf`, and the receiver requires the agent's proof of
possession (`docs/token-issuance-spec.md`, section "Agent Key Binding"); its attestations
carry it too (`docs/mandate-attestation-spec.md`, section 4 bis). A mandate bound
to a key cannot be delegated, which this template already forbids.

## Limits

- An order token lives at most 30 seconds and carries `amr_registry_check`: the system
  that receives the order must call `check_action_token` before acting.
- Withdrawing the mandate (`revoke_mandate`) stops new tokens at once
  (`mandate_status_revoked`). It does not recall a token already issued: that token
  stays valid offline until it expires, at most 30 seconds for an order and at most
  `AMR_TOKEN_LIFETIME_SECONDS` (300 by default) for the other actions. A receiving system
  that calls `check_action_token` before acting refuses it at once
  (`mandate_status_revoked`): required for an order, which carries
  `amr_registry_check`; for a booking, or a draft about to be filed, only if that system
  chooses to call it. The registry does not recall drafts the agent already handed
  over: they stay with the practice, for a human to validate or discard.
  A mandate attestation already issued also stays valid until it expires
  (`AMR_ATTESTATION_LIFETIME_SECONDS`, 900 by default); `revoke_mandate` reports the
  tokens and attestations still outstanding.
- The ceiling applies to each order. There is no cumulative ceiling per period in this
  template: several orders can add up. A principal who needs a total cap adds
  `period_max_amount` and `period_days` to the arguments before calling `create_mandate`
  (`kwargs.update(period_max_amount="300", period_days=30)`). The token issuer then sums
  every token issued in the window under this mandate and its sub-mandates that declares
  an amount in its currency, used or not, and refuses one that would exceed it. The cap
  binds this mandate only: a new mandate starts again at zero. The mandate still carries
  the template's `template_digest`, a label: its sealed perimeter is the template's plus
  the cap, which can only tighten it.
- `appointment.book` must not notify the patient: a confirmation sent to the patient is
  a patient message, which this template forbids.
- The agent names the action type it asks a token for. The system that receives the
  token must map each real operation to the right type (a draft that is actually sent
  is `letter.send` or `patient_message.send`).
- Delegation is off for mandates under this one. The agent must not have access to
  `create_mandate` itself, or it could register a new root mandate for a sub-agent
  (README, deployment rule).
- The registry checks a principal signature against the key registered for `principal_id`:
  it does not check that the person who holds that key may bind the facility, nor any
  delegation of that power (section "Who signs the mandate").
- The registry records `agent_id` as the principal writes it: it does not check that a
  publisher declares an agent under that identifier, nor what the declaration says
  (section "Naming the agent as its publisher declares it").
- The registry records the organ decision as the principal declares it: it does not check that
  the decision exists, nor the identity of the persons it designates.
- The registry records the supporting documents as the principal declares them: it does
  not check that they exist, who issued them, or what they say.
- `verify_mandate` and `get_proof` read the decision of the mandate asked about: for a
  sub-mandate under a mandate that records one, they return `null` (look at the parent).
  The same holds for the supporting documents.
- They do not recompute the mandate hash: a mandate written before this version with a
  free metadata key `organ_decision` in exactly the canonical form would be shown as a
  decision without being sealed. The same holds for a free metadata key
  `supporting_documents`.
- `prepare_mandate_signature` and `prepare_mandate_pdf` do not check the form of the
  decision or of the supporting documents: a malformed one, a piece dated in the future
  or pieces on a sub-mandate are refused by `create_mandate`, after the principal has
  signed.
- `triage` is forbidden as an action type. The registry does not see the order in which the agent
  handles requests: the system that receives the tokens must not let the agent rank
  patients by urgency through another action. Emergency triage is listed as high-risk in
  AI Act Annex III, point 5(d).
- Templates are a Python API for now: no MCP tool lists them yet.

> **Legal references are pointers, marked `to_verify`.** They have not been reviewed
> by counsel and are not legal advice.

## Legal references and their sources

Checked against the texts in force on 26 November 2026. Within this template the agent is
likely not a high-risk AI system: the template gives it none of the medical purposes of
MDR Art. 2(1) and forbids triage, though the classification depends on the intended
purpose its provider sets. For the practice as deployer, the main AI Act duty that applies
now is Art. 4; the Art. 5 prohibitions also apply, and Art. 50 duties fall mainly on the
provider. Art. 14 and Art. 26 apply only if the agent is high-risk.

| Reference | What it says, for this agent | Source |
|---|---|---|
| GDPR Art. 9(1), 9(2)(h), 9(3) | Health data may be processed for care and the management of health services by or under the responsibility of a professional bound by secrecy: here, the practitioner. | [EUR-Lex, CELEX 32016R0679](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32016R0679) |
| GDPR Art. 28 | When the provider that runs the agent processes patient data only for the practice or facility, it is a processor: a written contract is required. | [EUR-Lex, CELEX 32016R0679](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32016R0679) |
| GDPR Art. 35 and recital 91 | A practitioner working alone does not process health data on a large scale (recital 91), so Art. 35(3)(b) does not apply. Whether an AI agent on health data still needs an impact assessment under Art. 35(1) and the CNIL list must be checked. | [EUR-Lex, CELEX 32016R0679](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32016R0679) |
| AI Act Art. 4 | Measures to support the AI literacy of staff; no specific level is required. Applies since 2 February 2025 (Art. 113, point (a)); wording replaced by Regulation (EU) 2026/1744, in force since 27 July 2026. | [EUR-Lex, CELEX 32024R1689](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32024R1689), [CELEX 32026R1744](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32026R1744) |
| AI Act Art. 6, Annex I (point 11), Annex III (point 5), as amended; MDR Art. 2(1) | How to check the agent is not high-risk. Software is a medical device only with a medical purpose set by its provider; Art. 6(1a), added in 2026, says tools used only for service efficiency, automation or convenience are not safety components; Annex III, point 5(d) lists emergency triage. | [EUR-Lex, consolidated text of 27 July 2026](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:02024R1689-20260727), [CELEX 32017R0745](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32017R0745) |
| AI Act Art. 14 and Art. 26 | Only if high-risk: oversight designed in by the provider (Art. 14), deployer duties (Art. 26). From 2 December 2027 (Annex III) or 2 August 2028 (Annex I), Art. 113 as amended by Regulation (EU) 2026/1744. Neither article was amended. | [EUR-Lex, consolidated text of 27 July 2026](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:02024R1689-20260727) |
| Code de la santé publique, L1110-4 | Medical secrecy binds everyone working with the practice; sharing between professionals caring for the patient, only what is strictly necessary, and outside the care team only with the patient's consent. Version in force since 4 August 2021. | [Legifrance](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000043895798) |
| Code de la santé publique, L1111-8 | Storing health data on behalf of the practice requires the HDS certificate (version in force since 1 July 2025, law n° 2024-449). It may concern the platform that runs the agent; the registry needs no patient data. | [Legifrance](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000049577902) |

Open point: whether a model that only processes a patient record for a moment, without
keeping it, "hosts" health data under L1111-8 has not been checked (Art. R1111-8-8).

## Use

```python
from amr.templates import get_template
from amr.tools.create_mandate import create_mandate

template = get_template("agent-sante-rgpd")
await create_mandate(
    principal_id="org:cabinet-medical",
    agent_id="agent:assistant-cabinet",
    scope=template.summary,
    legal_basis_regulation="Delegation of authority",
    legal_basis_article="Section 2",
    duration_hours=template.default_duration_hours,
    **template.create_mandate_kwargs(
        max_amount="50",  # optional lower ceiling
        metadata={"client_ref": "CAB-001"},  # optional own annotations
    ),
)
```

End to end, with that mandate:

```text
issue_action_token(..., action_type="patient_record.read")       -> token
issue_action_token(..., action_type="supplies.order",
                   action_metadata_json='{"amount": "35.90", "currency": "EUR"}') -> token
issue_action_token(..., action_type="prescription.create")
  -> {"denied": true, "reason": "action_out_of_scope", "detail": "forbidden:prescription"}
issue_action_token(..., action_type="patient_message.send")
  -> {"denied": true, "reason": "action_out_of_scope", "detail": "forbidden:patient_message.send"}
create_mandate(principal_id="agent:assistant-cabinet", parent_mandate_id=<mandate>, ...)
  -> {"code": "delegation_not_allowed", ...}
```

These calls are the end-to-end tests in `tests/test_templates.py`.

## Machine-readable template

The JSON below is `template.to_json(indent=2)`; a test checks that it matches the code.
`template.digest()` is the SHA-256 of its compact form.

```json
{
  "actions": {
    "agent.create": "Forbidden: create a sub-agent (delegation is off as well).",
    "appointment.book": "Book a slot in the practice's own schedule.",
    "appointment.propose": "Propose an appointment slot, to be confirmed by a human.",
    "appointment.read": "Read the practice schedule.",
    "diagnosis": "Forbidden: state or record a diagnosis.",
    "letter.draft": "Draft a letter (referral, report, administrative) for validation.",
    "letter.send": "Forbidden: send a letter; a human validates and sends it.",
    "patient_message.draft": "Draft a message to a patient, sent only by a human.",
    "patient_message.send": "Forbidden: send a message to a patient without a human.",
    "patient_record.delete": "Forbidden: delete anything from the patient record.",
    "patient_record.export": "Forbidden: export or transfer the patient record.",
    "patient_record.read": "Read the patient record needed for the task at hand.",
    "patient_record.write": "Forbidden: write to or change the patient record.",
    "prescription": "Forbidden: create, renew or change any prescription.",
    "supplies.order": "Order supplies, each order carrying amount and currency, at or below the ceiling.",
    "triage": "Forbidden: sort or rank patients or their requests by medical urgency."
  },
  "default_duration_hours": 720.0,
  "legal_references": [
    {
      "reference": "Regulation (EU) 2016/679 (GDPR), Art. 9(1), 9(2)(h) and 9(3)",
      "status": "to_verify",
      "topic": "Under 9(2)(h) and 9(3), health data may be processed for care and the management of health services by or under the responsibility of a professional bound by secrecy: here, the practitioner."
    },
    {
      "reference": "Regulation (EU) 2016/679 (GDPR), Art. 28",
      "status": "to_verify",
      "topic": "When the provider that runs the agent processes patient data only for the practice or facility, it is a processor: a written contract is required."
    },
    {
      "reference": "Regulation (EU) 2016/679 (GDPR), Art. 35 and recital 91",
      "status": "to_verify",
      "topic": "Recital 91: a practitioner working alone does not process health data on a large scale, so Art. 35(3)(b) does not apply. Whether an AI agent on health data still needs an impact assessment under Art. 35(1) and the CNIL list must be checked."
    },
    {
      "reference": "Regulation (EU) 2024/1689 (AI Act), Art. 4, as replaced by Regulation (EU) 2026/1744",
      "status": "to_verify",
      "topic": "AI literacy: every deployer takes measures to support the AI literacy of its staff; no specific level is required. Applies since 2 February 2025; current wording since 27 July 2026."
    },
    {
      "reference": "Regulation (EU) 2024/1689 (AI Act), Art. 6, Annex I (point 11) and Annex III (point 5), as amended by Regulation (EU) 2026/1744; Regulation (EU) 2017/745, Art. 2(1)",
      "status": "to_verify",
      "topic": "Check that the agent is not high-risk. The template gives it none of the medical purposes of MDR Art. 2(1) and forbids triage (Annex III, point 5(d)); the classification depends on the intended purpose its provider sets."
    },
    {
      "reference": "Regulation (EU) 2024/1689 (AI Act), Art. 14 and Art. 26",
      "status": "to_verify",
      "topic": "Only if the agent is high-risk: oversight built into the system by its provider (Art. 14) and the deployer's duties (Art. 26). From 2 December 2027 (Annex III) or 2 August 2028 (Annex I), Regulation (EU) 2026/1744."
    },
    {
      "reference": "Code de la santé publique (FR), Art. L1110-4",
      "status": "to_verify",
      "topic": "Medical secrecy binds everyone working with the practice; information is shared between professionals caring for the patient, only what is strictly necessary, and outside the care team only with the patient's consent. Version in force since 4 August 2021."
    },
    {
      "reference": "Code de la santé publique (FR), Art. L1111-8",
      "status": "to_verify",
      "topic": "Whoever stores health data on behalf of the practice must hold the HDS certificate (version in force since 1 July 2025). It may concern the platform that runs the agent; the registry needs no patient data."
    }
  ],
  "notes": [
    "Legal references are pointers to check, not legal advice.",
    "The 100 EUR ceiling is a starting value: the principal may set a lower one.",
    "The ceiling applies to each order. There is no cumulative ceiling per period in this template: several orders can add up, so a principal who needs a total cap adds period_max_amount and period_days to the create_mandate arguments.",
    "appointment.book must not notify the patient: a confirmation sent to the patient is a patient message, which this template forbids.",
    "The agent names the action type it asks a token for: the system that receives the token must map each real operation to the right type (a draft that is actually sent is letter.send or patient_message.send).",
    "Delegation is off for mandates under this one. The agent must not have access to create_mandate itself, or it could register a new root mandate for a sub-agent.",
    "When a body authorized the agent, record its decision (organ_decision) with the persons or roles it designates. The registry records what the principal declares: it does not check that the decision exists or that the people named are who they say.",
    "In a facility, list the pieces behind the authorization with supporting_documents, one per piece: record of processing and impact assessment (data protection officer), security opinion (security officer), validation of the governance body, usage charter. The registry records them as the principal declares them: it does not check that they exist or what they say.",
    "triage is forbidden as an action type. The registry does not see the order in which the agent handles requests: the system that receives the tokens must not let the agent rank patients by urgency through another action (emergency triage is listed as high-risk in AI Act Annex III, point 5(d)).",
    "Whether a model that only processes a patient record for a moment, without keeping it, hosts health data under Code de la santé publique L1111-8 has not been checked (Art. R1111-8-8).",
    "Minimum threshold per risk class: an order of supplies cannot be undone, so its token lives at most 30 seconds and carries amr_registry_check. A mandate may shorten the window or widen the class, never lengthen it or drop the check."
  ],
  "organ_decision": "optional",
  "perimeter": {
    "allowed_actions": [
      "appointment.book",
      "appointment.propose",
      "appointment.read",
      "letter.draft",
      "patient_message.draft",
      "patient_record.read",
      "supplies.order"
    ],
    "amount_actions": [
      "supplies.order"
    ],
    "currency": "EUR",
    "delegation_allowed": false,
    "forbidden_actions": [
      "agent.create",
      "diagnosis",
      "letter.send",
      "patient_message.send",
      "patient_record.delete",
      "patient_record.export",
      "patient_record.write",
      "prescription",
      "triage"
    ],
    "max_amount": "100",
    "risk_classes": [
      {
        "actions": [
          "supplies.order"
        ],
        "max_token_seconds": 30,
        "name": "irreversible",
        "registry_check": true
      }
    ]
  },
  "sector": "health",
  "stewardship": {
    "handover": "Provisional baseline published by the registry until a body of the health sector takes it over; that body then holds the template and its versions.",
    "held_by": "mandatia registry (mandatia.eu)",
    "reviewers": [],
    "status": "provisional"
  },
  "summary": "Assist a medical practice or facility: read the patient record, handle the practice schedule, draft letters and patient messages for human validation, order supplies under a ceiling. Never prescribe, diagnose, triage by urgency, change or export the record, contact a patient directly, or create a sub-agent.",
  "template_id": "agent-sante-rgpd",
  "title": "Healthcare practice assistant agent (GDPR health data)",
  "version": "1.3.3"
}
```
