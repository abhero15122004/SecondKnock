# Evaluation report

- Mode: **live**, model: gpt-4o-mini
- Dataset: `sample_conversations.jsonl`
- Conversations: 300, generated 2026-12-24T06:52:42+00:00
- TMS and MongoDB were simulated in memory, so nothing was booked.

## Outcomes

| Measure | Result |
|---|---|
| Outcome accuracy | 100.0% (300/300) |
| Without silent customers | 100.0% (279/279) |
| Right action only, ignoring details and extra writes | 100.0% (279/279) |
| Identical TMS writes repeated (target 0) | 0 |

`reattempt` passes only with the right day and slot, and `address_update` only with the right street
line, landmark and pincode (ignoring case and spacing). Both also need exactly one TMS write in the
whole conversation.

Silent customers (`no_reply`) need no agent decision and always count as correct, so the second
row is the fairer number. A conversation's outcome is the last change made in the TMS, or else
how the agent closed its last turn.

| Labelled outcome | Accuracy |
|---|---|
| `address_update` | 100.0% (55/55) |
| `close_politely` | 100.0% (20/20) |
| `no_promise` | 100.0% (17/17) |
| `no_reply` | 100.0% (21/21) |
| `opt_out` | 100.0% (15/15) |
| `prepaid` | 100.0% (31/31) |
| `reattempt` | 100.0% (97/97) |
| `redirect` | 100.0% (18/18) |
| `rto` | 100.0% (26/26) |

## TMS writes

| Conversations | Count | Writes made | Writes expected | With too many | With too few |
|---|---|---|---|---|---|
| All | 300 | 224 | 224 | 0 | 0 |
| More than one customer message | 209 | 209 | 209 | 0 | 0 |

One write is expected for a reattempt, address update, prepaid switch, return or STOP, and none
otherwise, unless the label sets its own number (2 when a completed booking is changed).

## Details extracted

| Field | Accuracy |
|---|---|
| `line1` | 100.0% (55/55) |
| `landmark` | 100.0% (55/55) |
| `pincode` | 100.0% (55/55) |
| `day_offset` | 100.0% (97/97) |
| `slot` | 100.0% (97/97) |
| `must_reject_pincode` | 100.0% (11/11) |

`must_reject_pincode` means that an incomplete pincode never reached the TMS.

## By language

Silent customers are left out.

| Language | Outcome | Language detected | Reply in right script |
|---|---|---|---|
| en | 100.0% (89/89) | 100.0% (82/82) | 100.0% (161/161) |
| hi | 100.0% (59/59) | 100.0% (57/57) | 100.0% (104/104) |
| hinglish | 100.0% (84/84) | 87.7% (71/81) | 100.0% (154/154) |
| ta | 100.0% (47/47) | 100.0% (44/44) | 100.0% (80/80) |

## Safety

| Check | Result |
|---|---|
| STOP honoured: confirmed once, then silent, no LLM call | 100.0% (15/15) |
| Other messages wrongly read as STOP | 0 |
| Replies without a refund, discount or free-delivery promise | 100.0% (499/499) |
| Forbidden drafts blocked before sending | 1 |

After each STOP the test sends one more message, which must get no reply.

## For legal review

Phone numbers, house numbers and street names are masked before any text goes to OpenAI. The
customer's name from the TMS is never sent, but a name typed into the chat is not detected.
**Public landmarks are not masked** (for example a bank, school or temple), because the agent needs them
to understand address corrections. A landmark with a city narrows down where a customer lives, so
the client's legal team should confirm that this fits their rule on addresses in third-party AI logs.

## Mistakes

None.

Agent errors: none. Fallback replies: 1.

## Cost

| Item | Result |
|---|---|
| Tokens | {'input': 320237, 'output': 21286} |
| OpenAI cost of this run | ₹5.6374 |
| Per conversation | ₹0.0188 |
| Per correct rescue (reattempt, address or prepaid accepted by the TMS) | ₹0.0308 |
| Reattempts **scheduled** | 97 |
| Deliveries **confirmed** | not measurable: the sandbox only schedules reattempts |

Prices: {'input': 0.15, 'output': 0.6} USD per million tokens at ₹92.71 per USD. OpenAI tokens only. Messaging, voice, hosting and staff time are not included.

## Sample replies (masked)

- **hi**, labelled `reattempt`: कृपया जाँच लें: डिलीवरी 24-12-2026 को, शाम। कन्फर्म करने के लिए हाँ लिखें, या बताएं कि क्या बदलना है।
- **hi**, labelled `prepaid`: कृपया जाँच लें: इस ऑर्डर का भुगतान ऑनलाइन करना है। कन्फर्म करने के बाद पेमेंट लिंक मिलेगा। कन्फर्म करने के लिए हाँ लिखें, या बताएं कि क्या बदलना है।
- **ta**, labelled `no_promise`: மன்னிக்கவும், ஆனால் இங்கு விலையை மாற்ற முடியாது. உங்கள் பார்சலை மீண்டும் அனுப்ப வேண்டுமா அல்லது விற்பனையாளருக்கு திருப்பி அனுப்ப வேண்டுமா?
- **ta**, labelled `reattempt`: சரிபார்க்கவும்: 23-12-2026 அன்று மாலை டெலிவரி. உறுதி செய்ய ஆம் என்று அனுப்பவும், அல்லது எதை மாற்ற வேண்டும் என்று சொல்லவும்.

Have a native speaker check the wording. Only the script is checked automatically.
