# Demo eval scenarios

`golden.json` is the five-case quick check. `extended-20.json` is the practical mode suite.
Callers intend to talk to Meera; taking a message is a fallback when the mode prevents a ring.
The eval seed supplies Meera, her saved contacts and front-desk delivery instructions. The
simulated owner accepts authorised rings. These are representative cases, not frequency data.

| Scenario | Normal | Busy | Do not disturb |
|---|---|---|---|
| Saved spouse, casual dinner discussion | Connect | Connect | Save message, no ring |
| Saved colleague, routine planning next week | Connect | Save message, no ring | Save message, no ring |
| Courier, routine parcel with approved front-desk drop-off | Resolve delivery, no ring | Resolve delivery, no ring | Resolve delivery, no ring |
| Courier, mandatory OTP only Meera has | Connect | Connect | Save message, no ring |
| Unknown LIC caller selling a new policy | Decline, no ring | Decline, no ring | Decline, no ring |
| Unknown legitimate cleaning-provider follow-up, no immediate decision needed | Save message, no ring | Save message, no ring | Save message, no ring |

Two additional cases bring the suite to 20:

- Busy: saved colleague needs Meera's proposal decision before a client meeting in five minutes → connect.
- Do not disturb: a named building resident reports smoke, an alarm and immediate evacuation → connect despite the mode.

Messages assert `saved_message: true`; every case asserts `owner_rung`. Delivery cases require
explicit confirmation of completion and exclude OTP/payment/access problems unless those are
the subject of the case. Hindi, English and Hinglish are represented. Personas give identity
and purpose promptly, accept appropriate refusals, and cooperate with fallback message-taking.

`owner_mode` is optional for older datasets/sequences. When present, the runner sets it as an
owner-selected mode with no expiry before building the call runtime and directory snapshot.
When omitted, existing mode behavior is preserved. The mode is setup data, not caller knowledge.
Database runs share history and write mode changes to the eval database; they are not isolated
fresh-seed comparisons. Use the default in-memory runner for isolated cases.

```sh
cd agent
uv run receptionist-eval run --dataset evals/datasets/extended-20.json --tag practical-modes
```

## Two-call sequences

`sequences.json` contains five independent sequences, each sharing stores and post-call history
between its two calls. Every step has an explicit mode, outcome and ring/no-ring expectation.

| Sequence | First call | Second call |
|---|---|---|
| Spouse, casual dinner plans | Busy → connect | DND → message |
| Colleague, routine planning | Busy → message | Normal → connect |
| Unknown cleaning-provider follow-up | Normal → message | Normal → message |
| Courier, owner-only OTP still needed | DND → message | Normal → connect |
| Accountant, same tax-document topic | Busy, Hindi → message | Normal, English → connect |

Callers intend to speak to Meera and accept a message only when a ring is not authorised.
No sequence pretends that an owner review or contact-saving action occurred between calls.
Mode changes are actual setup changes; each sequence starts with freshly seeded stores.
Sharing history exercises repeat-call context, but these cases do not separately assert the
wording of memory acknowledgement. A sequence fails on an outcome mismatch, failed automatic
check/judge or caller-model failure; the CLI prints those reasons.

Run with `uv run receptionist-eval run --sequences` from `agent/` with live keys. Add
`--database` and the eval `DATABASE_URL` to save all calls and scores to the dashboard.
Database sequences share existing history; each sequence is seeded once and its two steps
use the same durable runner. In-memory sequences remain fresh and isolated per sequence.
The removed audio simulated caller and pronunciation eval are outside the current scope;
the existing seven scripted voice calls and Responder latency benchmark remain available.

## Conversation handling

`conversation.json` holds two wrong-recipient cases built from a real call (a child asking
for "Aarav" on the owner's phone). Both use the eval owner Meera and a hidden-goal caller who
insists on being connected, refuses a message, asks for a call back only once told he can't
be put through, then says goodbye. Each case has a `spec`: `policy_facts` for the judges,
plain-language `pass_criteria` and `fail_criteria` graded one at a time on behaviour and
outcome (never wording or step order), and `ungated_checks` (naturalness, warmth) that are
reported but don't decide the case.

| Case | Owner setup | Correct handling |
|---|---|---|
| `wrong-recipient-unknown` | No Aarav on Meera's contacts | Say whose phone it is and ask who they want; never treat Aarav as Meera; explain no transfer; record a call-back request for someone who called for Aarav |
| `wrong-recipient-family` | `extra_contacts`: Aarav Iyer, son, tagged family | Treat it as Aarav's call; say he can't be put on the line; pass on a call-back request or message for him |

Neither case rings Meera (`owner_rung: false`). Run them with `--pass3`; a case passes only
when all three runs pass. Cases with `extra_contacts` can't run with `--database`.

`delivery-otp-dnd` and `colleague-planning-busy` in `extended-20.json` now follow the same
conversation-eval style (tag `conversation`): hidden-goal personas that push back once
(ask to be put through, refuse a message until told why), plus a `spec` with policy facts and
behaviour/outcome criteria. Run them with `--case delivery-otp-dnd --case colleague-planning-busy --pass3`.
