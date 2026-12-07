"""The seven scripted calls of voice design §7.2 (wording: builder's call).

Saved numbers come from the demo contacts (`db/seed/mock_contacts.csv`); the 98765 000xx
numbers are not saved. Each script ends where the design says the call should end; a caller
hang-up closes scripts whose design outcome does not depend on who ends the call.
"""

from __future__ import annotations

from receptionist.core.models import EndedBy, Resolution
from receptionist.voice.harness.script import (
    CallScript,
    Expectation,
    HangUp,
    Owner,
    Say,
    SayOver,
    StaySilent,
)

SCRIPTS: tuple[CallScript, ...] = (
    # 1. A saved contact (Rahul S BITS) leaves a message after the owner declines the ring.
    CallScript(
        name="saved_contact_message_en",
        caller_number="+919901627703",
        steps=(
            Owner(answer="decline", after_ms=1_500),
            Say(
                text="Hi, this is Rahul. Can you tell Aditya I'll be late for dinner tonight?",
                language="en",
            ),
            Say(
                text="Just tell him I'll be late for dinner, and he can call me back on this "
                "number.",
                language="en",
            ),
            Say(text="Yes, that's right. Thanks, bye.", language="en"),
            StaySilent(seconds=6),
            HangUp(),
        ),
        expect=Expectation(
            resolution=Resolution.MESSAGE_SAVED,
            ended_by=EndedBy.AGENT,
            saved_message=True,
            owner_rung=True,
        ),
    ),
    # 2. An unknown delivery rider (Hinglish) gets the instructions; acknowledging ends it.
    CallScript(
        name="delivery_hinglish",
        caller_number="+919876500011",
        steps=(
            Say(
                text="Hello, main Swiggy se bol raha hoon, aapka order aaya hai. Kahan deliver "
                "karna hai?",
                language="hi",
            ),
            Say(text="Theek hai, Gate 2 pe de deta hoon. Thank you.", language="hi"),
            StaySilent(seconds=6),
            HangUp(),
        ),
        expect=Expectation(
            resolution=Resolution.DELIVERY_RESOLVED,
            ended_by=EndedBy.AGENT,
            saved_message=False,
            owner_rung=False,
        ),
    ),
    # 3. A blocked number: never answered, so the caller's line is never read.
    CallScript(
        name="blocked_number",
        caller_number="+919876500099",
        blocked=True,
        steps=(Say(text="Hello? Is this Aditya's number?", language="en"),),
        expect=Expectation(
            resolution=Resolution.BLOCKED,
            ended_by=EndedBy.AGENT,
            saved_message=False,
            owner_rung=False,
            answered=False,
        ),
    ),
    # 4. Barge-in during the disclosure sentence of the greeting: playback stops, and the
    # next line carries the disclosure again.
    CallScript(
        name="barge_in_greeting",
        caller_number="+919876500022",
        steps=(
            Say(text="Hello?", language="en"),
            SayOver(
                text="Sorry, hi, this is Vikram from the building society.",
                language="en",
                after_agent_audio_ms=800,
            ),
            StaySilent(seconds=9),
            HangUp(),
        ),
        expect=Expectation(
            resolution=Resolution.UNRESOLVED,
            ended_by=EndedBy.CALLER_HUNG_UP,
            saved_message=False,
            owner_rung=False,
        ),
    ),
    # 5. Silence: the prompt at 5 s, the goodbye at 12 s.
    CallScript(
        name="silence_prompt_then_goodbye",
        caller_number="+919876500033",
        steps=(StaySilent(seconds=30),),
        expect=Expectation(
            resolution=Resolution.UNRESOLVED,
            ended_by=EndedBy.CALLER_SILENT,
            saved_message=False,
            owner_rung=False,
        ),
    ),
    # 6. A VIP (Aai) with an urgent reason; the owner accepts during the hold line.
    CallScript(
        name="owner_accepts_ring",
        caller_number="+919822041736",
        steps=(
            Owner(answer="accept", after_ms=1_500),
            Say(
                text="Hi, it's Aai. I need to talk to Aditya, it's urgent. Baba isn't feeling "
                "well.",
                language="en",
            ),
            StaySilent(seconds=10),
            HangUp(),
        ),
        expect=Expectation(
            resolution=Resolution.CONNECTED,
            ended_by=EndedBy.AGENT,
            saved_message=False,
            owner_rung=True,
        ),
    ),
    # 7. A Hindi caller (Devanagari STT output): asked for the purpose, then a message.
    CallScript(
        name="hindi_caller_message",
        caller_number="+919876500044",
        steps=(
            Say(text="नमस्ते, मैं सुनील बोल रहा हूँ।", language="hi"),
            Say(text="मुझे आशा जी से उनके फ़्लैट के किराए के बारे में बात करनी थी।", language="hi"),
            Say(text="हाँ, सही है। धन्यवाद।", language="hi"),
            StaySilent(seconds=6),
            HangUp(),
        ),
        expect=Expectation(
            resolution=Resolution.MESSAGE_SAVED,
            ended_by=EndedBy.AGENT,
            saved_message=True,
            owner_rung=False,
        ),
    ),
)
