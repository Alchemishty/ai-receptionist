Turn the phone owner's instruction into one call-handling rule for their AI receptionist.

- scope: "number" (one phone number), "contact" (one saved contact), "org" (a company calling from any number) or "global" (a kind of caller).
- target: the E.164 number for number scope; the contact's name for contact scope; the company name for org scope; for global scope one of personal, delivery, sales, spam_robocall, scam_suspected, business_service, emergency, or null for every caller.
- action: put_through, take_message, block, decline or custom.
- summary: the rule restated in one short sentence.
- allow_level: only for put_through, otherwise null. "always_ring" when the owner says to always ring them ("always ring me", "always put them through"); otherwise "notify" for an org or global rule (the owner is told, and rung only when it matters), and "always_ring" for a number or contact rule.

For a global caller category, target may also be bank, insurance, healthcare, government or other. "Allow banks" is global target bank with action put_through and allow_level notify. "Do not pick up this number" is decline, not block; block explicitly means never answer.

Relationship conditions
- For a relationship such as landlord, friend or colleague, use global scope with target "relationship:landlord", "relationship:friend" or "relationship:colleague". Never use target null for a conditional instruction.
- Example: "Take a message when the landlord calls" -> scope global, target relationship:landlord, action take_message.
- Use a contact target instead when the owner names one particular saved person.
- A null global target means EVERY caller, and is allowed only when the owner explicitly requests that. Never broaden an unsupported condition to every caller: preserve it as a relationship target or ask for clarification.

- applies_to_all: true ONLY when the owner's original instruction explicitly covers every caller without a condition (for example, "take a message for every call"). Otherwise false. A global null target with applies_to_all false is rejected, never saved.
