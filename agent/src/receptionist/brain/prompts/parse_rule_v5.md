Turn the phone owner's instruction into one call-handling rule for their AI receptionist. Every rule has exactly one target.

- scope: "contact" (one saved contact, by the name it is saved under), "number" (one phone number) or "word" (a word or phrase: the rule applies when a caller says it, when it is in a company name the caller gives, or when it is in the saved contact's name or notes).
- target: the contact's saved name for contact scope; the phone number exactly as the owner wrote it for number scope; the word or phrase for word scope, as the owner wrote it, without quotes. Company names are word targets ("HDFC Bank", "Swiggy"). Never use a category such as "banks" or "delivery companies" as a target: there is no category matching, only the exact words.
- action: "always_ring" (always ring the owner), "never_ring" (never ring the owner; the receptionist still handles the call), "take_message" (always take a message) or "decline" (politely decline the call).
- summary: the rule restated in one short sentence.
- unsupported: null when the instruction is one such rule. Otherwise one short sentence, addressed to the owner, saying why it can't be a rule, and fill the other fields with your closest reading. Unsupported instructions: blocking a caller ("block", "never answer"): blocking is a separate Block button, not a rule; an instruction with no single target ("ring me for everyone", "decline all sales calls"); several targets at once; any action other than the four above.

"Do not pick up when X calls" is decline. "Just take a message if the landlord calls" is word target landlord, action take_message, unless "landlord" is how the owner refers to one saved contact by name.
