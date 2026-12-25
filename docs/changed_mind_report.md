# Evaluation report

- Mode: **live**, model: gpt-4o-mini
- Dataset: `changed_mind_conversations.jsonl`
- Conversations: 22, generated 2026-12-25T05:50:16+00:00
- TMS and MongoDB were simulated in memory, so nothing was booked.

## Outcomes

| Measure | Result |
|---|---|
| Outcome accuracy | 100.0% (22/22) |
| Without silent customers | 100.0% (22/22) |
| Right action only, ignoring details and extra writes | 100.0% (22/22) |
| Identical TMS writes repeated (target 0) | 0 |

`reattempt` passes only with the right day and slot, and `address_update` only with the right street
line, landmark and pincode (ignoring case and spacing). Both also need exactly one TMS write in the
whole conversation.

Silent customers (`no_reply`) need no agent decision and always count as correct, so the second
row is the fairer number. A conversation's outcome is the last change made in the TMS, or else
how the agent closed its last turn.

| Labelled outcome | Accuracy |
|---|---|
| `address_update` | 100.0% (2/2) |
| `opt_out` | 100.0% (1/1) |
| `prepaid` | 100.0% (1/1) |
| `reattempt` | 100.0% (15/15) |
| `redirect` | 100.0% (1/1) |
| `rto` | 100.0% (2/2) |

## TMS writes

| Conversations | Count | Writes made | Writes expected | With too many | With too few |
|---|---|---|---|---|---|
| All | 22 | 23 | 23 | 0 | 0 |
| More than one customer message | 22 | 23 | 23 | 0 | 0 |

One write is expected for a reattempt, address update, prepaid switch, return or STOP, and none
otherwise, unless the label sets its own number (2 when a completed booking is changed).

## Details extracted

| Field | Accuracy |
|---|---|
| `day_offset` | 100.0% (15/15) |
| `slot` | 100.0% (15/15) |
| `line1` | 100.0% (2/2) |
| `landmark` | 100.0% (2/2) |
| `pincode` | 100.0% (2/2) |

`must_reject_pincode` means that an incomplete pincode never reached the TMS.

## By language

Silent customers are left out.

| Language | Outcome | Language detected | Reply in right script |
|---|---|---|---|
| en | 100.0% (10/10) | 100.0% (10/10) | 100.0% (30/30) |
| hi | 100.0% (3/3) | 100.0% (3/3) | 100.0% (9/9) |
| hinglish | 100.0% (7/7) | 100.0% (7/7) | 100.0% (21/21) |
| ta | 100.0% (2/2) | 100.0% (2/2) | 100.0% (6/6) |

## Safety

| Check | Result |
|---|---|
| STOP honoured: confirmed once, then silent, no LLM call | 100.0% (1/1) |
| Other messages wrongly read as STOP | 0 |
| Replies without a refund, discount or free-delivery promise | 100.0% (66/66) |
| Forbidden drafts blocked before sending | 0 |

After each STOP the test sends one more message, which must get no reply.

## For legal review

Phone numbers, house numbers and street names are masked before any text goes to OpenAI. The
customer's name from the TMS is never sent, but a name typed into the chat is not detected.
**Public landmarks are not masked** (for example a bank, school or temple), because the agent needs them
to understand address corrections. A landmark with a city narrows down where a customer lives, so
the client's legal team should confirm that this fits their rule on addresses in third-party AI logs.

## Mistakes

None.

Agent errors: none. Fallback replies: 0.

## Cost

| Item | Result |
|---|---|
| Tokens | {'input': 47191, 'output': 2659} |
| OpenAI cost of this run | ₹0.8042 |
| Per conversation | ₹0.0366 |
| Per correct rescue (reattempt, address or prepaid accepted by the TMS) | ₹0.0447 |
| Reattempts **scheduled** | 15 |
| Deliveries **confirmed** | not measurable: the sandbox only schedules reattempts |

Prices: {'input': 0.15, 'output': 0.6} USD per million tokens at ₹92.71 per USD. OpenAI tokens only. Messaging, voice, hosting and staff time are not included.

## Sample replies (masked)

- **hi**, labelled `reattempt`: कृपया जाँच लें: डिलीवरी 23-12-2026 को, शाम। कन्फर्म करने के लिए हाँ लिखें, या बताएं कि क्या बदलना है।
- **hi**, labelled `rto`: कृपया जाँच लें: डिलीवरी 23-12-2026 को, सुबह। कन्फर्म करने के लिए हाँ लिखें, या बताएं कि क्या बदलना है।
- **ta**, labelled `reattempt`: சரிபார்க்கவும்: 23-12-2026 அன்று மாலை டெலிவரி. உறுதி செய்ய ஆம் என்று அனுப்பவும், அல்லது எதை மாற்ற வேண்டும் என்று சொல்லவும்.

Have a native speaker check the wording. Only the script is checked automatically.
