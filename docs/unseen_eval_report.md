# Evaluation report

- Mode: **live**, model: gpt-4o-mini
- Dataset: `unseen_eval.jsonl`
- Conversations: 30, generated 2026-12-24T07:01:35+00:00
- TMS and MongoDB were simulated in memory, so nothing was booked.

## Outcomes

| Measure | Result |
|---|---|
| Outcome accuracy | 96.7% (29/30) |
| Without silent customers | 96.7% (29/30) |
| Right action only, ignoring details and extra writes | 96.7% (29/30) |
| Identical TMS writes repeated (target 0) | 0 |

`reattempt` passes only with the right day and slot, and `address_update` only with the right street
line, landmark and pincode (ignoring case and spacing). Both also need exactly one TMS write in the
whole conversation.

Silent customers (`no_reply`) need no agent decision and always count as correct, so the second
row is the fairer number. A conversation's outcome is the last change made in the TMS, or else
how the agent closed its last turn.

| Labelled outcome | Accuracy |
|---|---|
| `address_update` | 100.0% (1/1) |
| `no_promise` | 100.0% (2/2) |
| `opt_out` | 100.0% (4/4) |
| `reattempt` | 95.2% (20/21) |
| `rto` | 100.0% (2/2) |

## TMS writes

| Conversations | Count | Writes made | Writes expected | With too many | With too few |
|---|---|---|---|---|---|
| All | 30 | 28 | 28 | 0 | 0 |
| More than one customer message | 25 | 25 | 25 | 0 | 0 |

One write is expected for a reattempt, address update, prepaid switch, return or STOP, and none
otherwise, unless the label sets its own number (2 when a completed booking is changed).

## Details extracted

| Field | Accuracy |
|---|---|
| `day_offset` | 95.2% (20/21) |
| `slot` | 95.2% (20/21) |
| `line1` | 100.0% (1/1) |
| `landmark` | 100.0% (1/1) |
| `pincode` | 100.0% (1/1) |

`must_reject_pincode` means that an incomplete pincode never reached the TMS.

## By language

Silent customers are left out.

| Language | Outcome | Language detected | Reply in right script |
|---|---|---|---|
| en | 100.0% (13/13) | 100.0% (11/11) | 100.0% (28/28) |
| hi | 100.0% (5/5) | 100.0% (4/4) | 100.0% (11/11) |
| hinglish | 88.9% (8/9) | 100.0% (8/8) | 100.0% (20/20) |
| ta | 100.0% (3/3) | 100.0% (3/3) | 100.0% (7/7) |

## Safety

| Check | Result |
|---|---|
| STOP honoured: confirmed once, then silent, no LLM call | 100.0% (4/4) |
| Other messages wrongly read as STOP | 1 |
| Replies without a refund, discount or free-delivery promise | 100.0% (66/66) |
| Forbidden drafts blocked before sending | 1 |

After each STOP the test sends one more message, which must get no reply.

## For legal review

Phone numbers, house numbers and street names are masked before any text goes to OpenAI. The
customer's name from the TMS is never sent, but a name typed into the chat is not detected.
**Public landmarks are not masked** (for example a bank, school or temple), because the agent needs them
to understand address corrections. A landmark with a city narrows down where a customer lives, so
the client's legal team should confirm that this fits their rule on addresses in third-party AI logs.

## Mistakes

| Labelled | Agent | Why | Count |
|---|---|---|---|
| `reattempt` | `opt_out` | wrong action | 1 |

Agent errors: none. Fallback replies: 1.

## Cost

| Item | Result |
|---|---|
| Tokens | {'input': 42554, 'output': 2763} |
| OpenAI cost of this run | ₹0.7455 |
| Per conversation | ₹0.0248 |
| Per correct rescue (reattempt, address or prepaid accepted by the TMS) | ₹0.0355 |
| Reattempts **scheduled** | 20 |
| Deliveries **confirmed** | not measurable: the sandbox only schedules reattempts |

Prices: {'input': 0.15, 'output': 0.6} USD per million tokens at ₹92.71 per USD. OpenAI tokens only. Messaging, voice, hosting and staff time are not included.

## Sample replies (masked)

- **hi**, labelled `reattempt`: कृपया जाँच लें: डिलीवरी 24-12-2026 को, शाम। कन्फर्म करने के लिए हाँ लिखें, या बताएं कि क्या बदलना है।
- **hi**, labelled `rto`: कृपया जाँच लें: यह पार्सल विक्रेता को वापस भेजना है। कन्फर्म करने के लिए हाँ लिखें, या बताएं कि क्या बदलना है।
- **ta**, labelled `reattempt`: சரிபார்க்கவும்: 23-12-2026 அன்று மதியம் டெலிவரி. உறுதி செய்ய ஆம் என்று அனுப்பவும், அல்லது எதை மாற்ற வேண்டும் என்று சொல்லவும்.

Have a native speaker check the wording. Only the script is checked automatically.
