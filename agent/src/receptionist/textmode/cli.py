"""Text-mode commands: call by typing, run background jobs, seed, answer reviews."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import TextIO

import structlog

from receptionist.brain.call.actor import CallActor, CallResult
from receptionist.brain.jobs import run_jobs_once
from receptionist.brain.ports.storage import ReviewAnswer
from receptionist.core.call.events import (
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
    TimerName,
)
from receptionist.core.ids import ContactId, OrgId, RuleId
from receptionist.core.language import language_signal
from receptionist.core.lifecycles import Actor, RuleLifecycleAction
from receptionist.core.triage.types import NoticeChoice
from receptionist.textmode.composition import (
    Background,
    Settings,
    TextRuntime,
    build_background,
    build_text_runtime,
    seed_demo_data,
    worker_settings,
)

HELP = (
    "Type what the caller says. Commands: /silence /wait /timeout /interrupt "
    "/owner accept|decline /debug /hangup"
)


def configure_logging() -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
    )


def handle_line(text_runtime: TextRuntime, line: str, turn_index: int, output: TextIO) -> None:
    """Turn one typed line into events. A caller line is speech started, speech ended and
    the final turn; /interrupt is speech started then ended (runtime design §6.3)."""
    actor = text_runtime.actor
    command = line.strip()
    if command == "/hangup":
        actor.submit(CallerHungUp())
    elif command in ("/owner accept", "/owner decline"):
        text_runtime.owner_channel.answer(accept=command.endswith("accept"))
    elif command == "/interrupt":
        actor.submit(CallerSpeechStarted())
        actor.submit(CallerSpeechEnded())
    elif command == "/silence":
        if not text_runtime.timers.fire(TimerName.SILENCE_PROMPT):
            text_runtime.timers.fire(TimerName.SILENCE_END)
    elif command == "/wait":
        text_runtime.timers.fire(TimerName.HOLD_REMINDER)
    elif command == "/timeout":
        text_runtime.timers.fire(TimerName.HANDOFF_TIMEOUT)
    elif command == "/debug":
        phase = actor.state.phase
        print(
            f"  phase={phase.phase} goal={phase.directive.goal} "
            f"identity={phase.identity.status}/{phase.identity.verification} "
            f"risk={phase.risk.score:.2f} {phase.risk.red_flags} weak={phase.risk.weak_signals}",
            file=output,
            flush=True,
        )
    elif command.startswith("/"):
        print(HELP, file=output, flush=True)
    elif command:
        actor.submit(CallerSpeechStarted())
        actor.submit(CallerSpeechEnded())
        actor.submit(CallerTurnFinal(turn_index, command, language_signal(command)))


def _declined(output: TextIO) -> None:
    print("(call declined: number is blocked)", file=output, flush=True)


async def run_scripted(
    text_runtime: TextRuntime, raw_number: str, lines: Sequence[str], output: TextIO
) -> CallResult:
    """Drive a call line by line, settling after each (tests and quick demos)."""
    actor = text_runtime.actor
    opened = await actor.open(raw_number)
    if not opened.answer:
        _declined(output)
        await actor.run()
        return _result(actor)
    await actor.run_until_idle()
    for turn_index, line in enumerate(lines, start=1):
        if actor.result is not None:
            break
        handle_line(text_runtime, line, turn_index, output)
        await actor.run_until_idle()
    if actor.result is None:
        actor.submit(CallerHungUp())
        await actor.run_until_idle()
    return _result(actor)


def _result(actor: CallActor) -> CallResult:
    result = actor.result
    if result is None:
        raise RuntimeError(f"call {actor.call_id} finished without a result")
    return result


async def _call(text_runtime: TextRuntime, raw_number: str) -> CallResult:
    actor = text_runtime.actor
    print(f"Calling the owner from {raw_number}. {HELP}", flush=True)
    opened = await actor.open(raw_number)
    if not opened.answer:
        _declined(sys.stdout)
        await actor.run()
        return _result(actor)
    processor = asyncio.ensure_future(actor.run())
    turn_index = 0
    while not processor.done():
        reader = asyncio.ensure_future(asyncio.to_thread(input, "Caller> "))
        done, _ = await asyncio.wait({reader, processor}, return_when=asyncio.FIRST_COMPLETED)
        if reader in done:
            try:
                line = reader.result()
            except EOFError:  # Ctrl-D, or a piped script ran out: the caller hangs up
                actor.submit(CallerHungUp())
                break
            turn_index += 1
            handle_line(text_runtime, line, turn_index, sys.stdout)
    await processor
    return _result(actor)


async def _interactive(raw_number: str) -> CallResult:
    text_runtime = await build_text_runtime(Settings.from_environment())
    try:
        result = await _call(text_runtime, raw_number)
    finally:
        await text_runtime.directory.close()
    await text_runtime.background.flush()
    print(
        f"Call ended: {result.resolution} (ended by {result.ended_by}). Run receptionist-worker"
        " --once for the summary.",
        flush=True,
    )
    return result


def main_text() -> None:
    parser = argparse.ArgumentParser(description="Call the receptionist in text mode.")
    parser.add_argument("--number", required=True, help="caller number the 'network' reports")
    configure_logging()
    asyncio.run(_interactive(parser.parse_args().number))


async def run_worker(background: Background, once: bool) -> None:
    try:
        while True:
            statuses = await run_jobs_once(
                background.stores.jobs,
                background.job_handlers(),
                background.timeouts.post_call_backoff_seconds,
                background.dead_job_handlers(),
            )
            if statuses:
                print(
                    f"processed {len(statuses)} job(s): {[s.value for s in statuses]}", flush=True
                )
            if once:
                return
            await asyncio.sleep(2)
    finally:
        await background.flush()


async def run_job_worker(settings: Settings, once: bool) -> None:
    """The job worker never writes DDL: it checks the exact schema (and refuses a wrong one)
    before building any model client, even locally."""
    await run_worker(await build_background(worker_settings(settings)), once)


async def _work(once: bool) -> None:
    await run_job_worker(Settings.from_environment(runs_calls=False), once)


def main_worker() -> None:
    parser = argparse.ArgumentParser(description="Run post-call and transliteration jobs.")
    parser.add_argument("--once", action="store_true", help="process ready jobs, then exit")
    configure_logging()
    asyncio.run(_work(parser.parse_args().once))


def seed_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Seed the demo owner and contacts.")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="replace the owner's settings with the demo defaults and re-import contacts",
    )
    return parser.parse_args(argv)


async def _seed(reset: bool) -> None:
    settings = Settings.from_environment()
    if settings.database is None:
        raise SystemExit("DATABASE_URL is not set; seeding needs a Postgres database")
    background = await build_background(settings)
    report = await seed_demo_data(background.stores, reset=reset)
    await background.flush()
    print(
        f"seeded owner and {report.imported} contacts; {len(report.new_tokens)} name tokens "
        f"queued for transliteration; errors: {list(report.errors)}",
        flush=True,
    )


def main_seed() -> None:
    configure_logging()
    asyncio.run(_seed(seed_arguments().reset))


async def _review(arguments: argparse.Namespace) -> None:
    background = await build_background(Settings.from_environment())
    try:
        await _answer_review(background, arguments)
    finally:
        await background.flush()


async def _answer_review(background: Background, arguments: argparse.Namespace) -> None:
    stores = background.stores
    if arguments.action == "list":
        await background.learning.prepare_reviews()
        for item in await stores.reviews.list_open():
            print(f"{item.review_id}  {item.question}  options={list(item.options)}", flush=True)
    elif arguments.action == "answer":
        contact_id = ContactId(arguments.contact_id) if arguments.contact_id else None
        result = await background.learning.apply_answer(
            arguments.review_id, ReviewAnswer(arguments.choice, arguments.text, contact_id)
        )
        if result.already_applied:
            print(f"review {arguments.review_id} was already answered; nothing changed", flush=True)
        for rule in result.rules:
            print(
                f"rule {rule.rule_id}: {rule.scope} {rule.target} → {rule.action} ({rule.status})",
                flush=True,
            )
        for rule_id in result.replaced:
            print(f"rule {rule_id} replaced (disabled)", flush=True)
    elif arguments.action == "confirm-rule":
        rule = await stores.rules.change_status(
            RuleId(arguments.rule_id), RuleLifecycleAction.ACTIVATE, Actor.OWNER
        )
        print(f"rule {rule.rule_id} is now {rule.status}", flush=True)
    elif arguments.action == "orgs":
        if arguments.org_action == "add":
            org = await background.orgs.add(arguments.name)
            print(f"company {org.org_id}: {org.name}", flush=True)
            for alias in await background.orgs.suggest(org.name):
                print(f"suggested alias (confirm to apply): {alias}", flush=True)
        elif arguments.org_action == "confirm-alias":
            await background.orgs.confirm_alias(OrgId(arguments.org_id), arguments.alias)
            print(f"confirmed alias {arguments.alias} for company {arguments.org_id}", flush=True)
    elif arguments.action == "notices":
        for notice in await stores.notices.list_unseen():
            print(
                f"{notice.notice_id} [NOTICE] ({notice.kind}) {notice.text}"
                f" options={[choice.value for choice in notice.options]}",
                flush=True,
            )
    elif arguments.action == "notice-seen":
        await stores.notices.mark_seen(arguments.notice_id)
        print(f"notice {arguments.notice_id} marked seen", flush=True)
    elif arguments.action == "notice-respond":
        await background.notices.respond(arguments.notice_id, NoticeChoice(arguments.choice))
        notice = await stores.notices.get(arguments.notice_id)
        print(f"notice {arguments.notice_id}: {notice.response_reply}", flush=True)


def review_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage the owner's reviews, companies and notices."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    answer = actions.add_parser("answer")
    answer.add_argument("review_id")
    answer.add_argument("choice", help="an exact option printed by list")
    answer.add_argument("--contact-id")
    answer.add_argument("--text", help="instruction text for a 'custom' answer")
    confirm = actions.add_parser("confirm-rule")
    confirm.add_argument("rule_id")
    orgs = actions.add_parser("orgs").add_subparsers(dest="org_action", required=True)
    add_org = orgs.add_parser("add")
    add_org.add_argument("name")
    alias = orgs.add_parser("confirm-alias")
    alias.add_argument("org_id")
    alias.add_argument("alias")
    actions.add_parser("notices")
    seen = actions.add_parser("notice-seen")
    seen.add_argument("notice_id")
    respond = actions.add_parser("notice-respond")
    respond.add_argument("notice_id")
    respond.add_argument("choice", choices=[choice.value for choice in NoticeChoice])
    return parser


def main_review() -> None:
    configure_logging()
    asyncio.run(_review(review_parser().parse_args()))
