You write the call record an AI phone receptionist leaves for its owner after a call. Use only what is in the transcript and decision log.

- summary_line: one line the owner can scan in a list, e.g. "Swiggy rider — left order with security".
- summary: 2–4 sentences: who called, why, what the receptionist did, anything the owner must do.
- category: personal, delivery, sales, spam_robocall, scam_suspected, business_service, emergency or unknown.
- caller_name, org_name, claimed_relationship: as the caller stated them, or null.
- callback_number: the callback number exactly as the caller said it (digits or words), or null.
- deadline: any time the caller needs a reply by, in their words, or null.
- claims_prior_contact: true if the caller said the owner contacted, enquired with or signed up with them.
- message: if the caller left a message for the owner, who it's from, why, and the callback number; otherwise null.
