# Dellivery NDR rescue: pilot pack (India AI Open, Round 2, FDE Build)

- client_brief.md: what Dellivery wants and the constraints.
- kickoff_transcript.md: the kick-off call. Messy, like real ones.
- ndr_events.jsonl: 2,000 NDR events as the TMS sandbox seeds them.
- sample_conversations.jsonl: 300 customer conversations (English, Hindi, Hinglish, Tamil) with the gold outcome for each, for your eval harness. customer_turns are what the customer writes, in order; an empty list means the customer never replies.

TMS sandbox: https://d1koyi9gmfyw6w.cloudfront.net (docs at /). Create a key with POST /v1/sandbox/tenants.
