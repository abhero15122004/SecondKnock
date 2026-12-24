# Discovery Note: Dellivery NDR Rescue

## 1. Problem and impact
Dellivery ships for about 2,000 D2C brands. About **18%** of cash-on-delivery (COD) orders fail on the first attempt and become a Non-Delivery Report (NDR). Each one that ends as a return (RTO) costs the brand **₹150–200** in two-way freight and pushes brands to leave.

## 2. Users
| User | What they need from this product |
|---|---|
| **Ops Head** (sponsor) | Fewer returns, proof that the agent writes the right thing to the TMS, and cost per rescue |
| **NDR desk** (40 people, Gurugram) | Only the cases that need a person, with the chat, the reason and a way to take over |
| **D2C brands** (10 in the pilot data) | Lower RTO, their own tone and limits, no promises made in their name |
| **COD customers** (English, Hindi, Hinglish, Tamil) | A quick fix in their own language, and an easy way to stop messages |

## 3. Today's manual process
1. A courier fails a delivery, and the TMS records an NDR with a reason.
2. The desk works through failed orders in a **spreadsheet** and **calls customers by hand**.
3. Only about **35%** are reached, usually after the courier has already marked the parcel for return.
4. The caller sorts out a new date, a corrected address (house number, landmark, pincode) or a switch to prepaid. If the customer insists they never ordered, it is marked RTO. Abusive calls are ended politely.
5. Parcels nobody rescues go back, and the brand pays the freight.

*To confirm with the desk:* how a call's result gets into the TMS today, and how long that takes.

**Where it breaks:** contact comes too late, calls go unanswered, and people spend time on cases a message could solve.

## 4. Success metrics (4-week pilot)
| Metric | Today | Target |
|---|---|---|
| RTO rate, pilot brands | 31% | **below 24%** |
| Re-attempt success | not given | **above 70%** |
| First contact after the NDR | usually after the RTO mark | **within 30 minutes** |
| Median time to resolve | not given | **under 2 hours** |
| Cost per rescued shipment | not given | **₹10 or less** |

In week 1, also measure wrong write-backs, the share of chats handed to a person, and STOP rate.

## 5. Scope and non-scope
| In scope | Not in scope |
|---|---|
| Import open NDRs from the TMS and message the customer first | Real WhatsApp or phone calls: chat is on the web, voice is simulated |
| Fix by chat: new slot, corrected address, prepaid, return, opt-out | Refunds, discounts or any price change |
| Read details back and write to the TMS only after a yes (STOP acts at once) | Taking payments: we only switch the order to prepaid |
| One reminder, then handover to the desk | Replacing the desk, which keeps the hard cases |
| Ops console: live list, chat, takeover, timeline, metrics | Courier routing, and parcels already returned |
| Tone, allowed actions and languages per brand | Languages beyond the four above |

**Main trade-off:** we chose correct, confirmed TMS writes over more channels. One wrong reschedule sends a courier out for nothing and costs trust.

## 6. What the data shows
From `scripts/analyze_datasets.py`: **2,000** NDR events (all COD, unique AWBs, attempts 1 and 2) and **300** labelled conversations, none malformed.

| Reason | NDR events | Conversations |
|---|---|---|
| Customer not reachable | 757 (37.9%) | 101 |
| Address issue | 462 (23.1%) | 70 |
| Future delivery requested | 270 (13.5%) | 47 |
| Customer refused | 266 (13.3%) | 45 |
| COD not ready | 245 (12.3%) | 37 |

- **Language:** missing in **30.7%** of events, so the agent detects it from the reply. Conversations: English 94, Hinglish 88, Hindi 69, Tamil 49.
- **Expected outcomes:** re-attempt 97, address update 55, prepaid 31, RTO 26, no reply 21, close politely 20, redirect 18, no promise 17, opt-out 15. So **75%** (224 of 300) end in a TMS write.

## 7. Approach
The LLM only works out what the customer wants. Plain Python checks dates, pincodes and brand limits, asks for a yes and writes to the TMS. Stack: FastAPI, LangGraph, MongoDB, Celery with Redis, React. API details are in [tms_api_contract.md](tms_api_contract.md).

## 8. Risks and open questions
| Risk | What we do |
|---|---|
| TMS fails at random or loses a response | Retries, idempotency keys, and checking the shipment when a write's result is unclear |
| Limit of 30 TMS requests a minute per key; webhooks drop events | Poll at a limited rate; more volume needs a higher limit |
| Agent misunderstands the customer | Read-back before every write except STOP, takeover by the desk, tests on the 300 conversations |
| Private data reaches the LLM or logs | Phones, house numbers and streets are masked. **Open:** landmarks and typed names are not, so Legal must approve |
| Pilot results can't be proven in the sandbox | It only schedules re-attempts. Real delivery results are needed to measure RTO |
