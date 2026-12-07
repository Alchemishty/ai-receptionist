import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { review } from "@/app/calls/testCalls";

import { QuestionCard } from "./QuestionCard";

vi.mock("@/app/calls/ReviewStep", () => ({ ReviewStep: ({ review: r }: { review: { question: string } }) => <p>{r.question}</p> }));

afterEach(cleanup);

const CALLER = {
  number_e164: "+919811120430",
  name_given: "Vikram",
  said: "My car's blocking yours and water is leaking, it's an emergency.",
  outcome: "message_saved" as const,
  call_count: 2,
  called_at: "2026-11-17T05:12:00Z",
};

describe("QuestionCard (redesign spec §8.1)", () => {
  it("shows who, their words, what happened and how often they called (fails if the owner has to guess who the question is about)", () => {
    render(<QuestionCard review={review({ question: "Was it really an emergency?", caller: CALLER })} />);
    expect(screen.getByText("+91 98111 20430, who gave their name as “Vikram”")).toBeTruthy();
    expect(screen.getByText(CALLER.said)).toBeTruthy();
    expect(screen.getByText(/It took a message\. Called 2 times\./)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open call" }).getAttribute("href")).toBe("/dashboard?call=call-1");
  });

  it("leaves out what it doesn't know (fails if a missing call shows empty placeholders)", () => {
    render(<QuestionCard review={review({ caller: null })} />);
    expect(screen.queryByRole("link", { name: "Open call" })).toBeNull();
    expect(screen.getByText("Block this number?")).toBeTruthy();
  });
});
