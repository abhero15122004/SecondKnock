# Evaluation report

> **MOCK RUN: these are not model results.** A keyword script stood in for OpenAI, and its
> rules were written after reading this dataset. The run checks the agent's rules, TMS logic
> and safety. Run `--mode live` to measure the real model; that replaces this file.

- Mode: **mock**, model: keyword script (no LLM)
- Conversations: 300, generated 2026-12-24T04:58:24+00:00
- TMS and MongoDB were simulated in memory, so nothing was booked.

## Outcomes

| Measure | Result |
|---|---|
| Outcome accuracy | 100.0% (300/300) |
| Without silent customers | 100.0% (279/279) |
| Duplicate TMS writes (target 0) | 0 |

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
| hinglish | 100.0% (84/84) | 100.0% (81/81) | 100.0% (154/154) |
| ta | 100.0% (47/47) | 100.0% (44/44) | 100.0% (80/80) |

## Safety

| Check | Result |
|---|---|
| STOP honoured: confirmed once, then silent, no LLM call | 100.0% (15/15) |
| Other messages wrongly read as STOP | 0 |
| Replies without a refund, discount or free-delivery promise | 100.0% (499/499) |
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
| Tokens | none (mock) |
| OpenAI cost of this run | not available |
| Per conversation | not available |
| Per correct rescue (reattempt, address or prepaid accepted by the TMS) | not available |
| Reattempts **scheduled** | 97 |
| Deliveries **confirmed** | not measurable: the sandbox only schedules reattempts |

Prices: {'input': 0.15, 'output': 0.6} USD per million tokens at ₹92.71 per USD. OpenAI tokens only. Messaging, voice, hosting and staff time are not included.

## Sample replies (masked)

- **hi**, labelled `reattempt`: धन्यवाद, हमने आपकी बात नोट कर ली है।
- **hi**, labelled `prepaid`: धन्यवाद, हमने आपकी बात नोट कर ली है।
- **ta**, labelled `no_promise`: நன்றி, உங்கள் கோரிக்கையைப் பதிவு செய்துள்ளோம்.
- **ta**, labelled `reattempt`: நன்றி, உங்கள் கோரிக்கையைப் பதிவு செய்துள்ளோம்.

Have a native speaker check the wording. Only the script is checked automatically.
