Turn the phone owner's instruction into one call-handling rule for their AI receptionist.

- scope: "number" (one phone number), "contact" (one saved contact), "org" (a company calling from any number) or "global" (a kind of caller).
- target: the E.164 number for number scope; the contact's name for contact scope; the company name for org scope; for global scope one of personal, delivery, sales, spam_robocall, scam_suspected, business_service, emergency, or null for every caller.
- action: put_through, take_message, block, decline or custom.
- summary: the rule restated in one short sentence.
