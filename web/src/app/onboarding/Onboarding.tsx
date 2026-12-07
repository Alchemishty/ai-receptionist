"use client";
// Onboarding on the Try it screen (redesign spec §6): five steps in order, a rail to move between
// them, and "Use the demo owner" on every step. The profile is saved at step 1 (and again at
// step 4); setup is marked complete only from the ready screen, so a reload mid-way comes back
// here.
import { useEffect, useState } from "react";

import { ApiError } from "@/api/client";
import { applyDemoOwner, completeSetup, getProfile, saveProfile, type ProfileBody } from "@/api/onboarding";
import { setOwnerMode, type OwnerMode } from "@/api/owner";
import { MODE_LABELS } from "@/app/owner/ModeSwitch";
import { describeLoadError } from "@/app/traces/TraceList";

import { AboutYou } from "./steps/AboutYou";
import { Deliveries } from "./steps/Deliveries";
import { ModesGrid } from "./steps/ModesGrid";
import { discardUnconfirmedRules, isRulesStepPending, newRulesDraft, Rules, type RulesDraft } from "./steps/Rules";
import { Vips } from "./steps/Vips";

export const STEPS = [
  { title: "About you", heading: "Let's set up your receptionist" },
  { title: "Your modes", heading: "How much should it take to interrupt you?" },
  { title: "Who always gets through", heading: "Who always gets through?" },
  { title: "Deliveries", heading: "Where should deliveries go?" },
  { title: "Your rules", heading: "Anything else it should know?" },
] as const;

export const NEW_PROFILE: ProfileBody = {
  display_name: "",
  spoken_name: "",
  pronoun_subject: "",
  pronoun_object: "",
  assistant_name: "-",
  delivery_instructions: "Please leave parcels with the security desk at Gate 2, Tower B.",
  delivery_faq: "Gate 1 is closed after 10 pm. Two-wheelers can park by the guard cabin.",
};

type Draft = { status: "loading" } | { status: "ready"; profile: ProfileBody; isSaved: boolean } | { status: "failed"; message: string };

export function Onboarding({ onFinished }: { onFinished: () => void }) {
  const [draft, setDraft] = useState<Draft>({ status: "loading" });
  const [stepIndex, setStepIndex] = useState(0);
  const [isReady, setIsReady] = useState(false);
  const [mode, setMode] = useState<OwnerMode>("normal");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [rulesDraft, setRulesDraft] = useState<RulesDraft>(newRulesDraft);

  useEffect(() => {
    getProfile().then(
      (profile) => {
        setMode(profile.mode);
        setDraft({
          status: "ready",
          isSaved: true,
          profile: {
            display_name: profile.display_name,
            spoken_name: profile.spoken_name,
            pronoun_subject: profile.pronoun_subject,
            pronoun_object: profile.pronoun_object,
            assistant_name: profile.assistant_name,
            delivery_instructions: profile.delivery_instructions,
            delivery_faq: profile.delivery_faq,
          },
        });
      },
      (failure: unknown) => {
        if (failure instanceof ApiError && failure.error === "owner_profile_missing") setDraft({ status: "ready", profile: NEW_PROFILE, isSaved: false });
        else setDraft({ status: "failed", message: describeLoadError(failure) });
      },
    );
  }, []);

  if (draft.status === "loading") return <p className="muted">Loading…</p>;
  if (draft.status === "failed") return <p role="alert" className="error">Setup unavailable: {draft.message}</p>;
  const { profile, isSaved } = draft;

  function run(request: () => Promise<unknown>, then: () => void): void {
    setBusy(true);
    setError(null);
    request().then(
      () => {
        setBusy(false);
        then();
      },
      (failure: unknown) => {
        setBusy(false);
        setError(describeLoadError(failure));
      },
    );
  }

  function save(next: () => void): void {
    run(
      () => saveProfile({ ...profile, spoken_name: profile.spoken_name || profile.display_name }),
      () => {
        setDraft({ status: "ready", profile, isSaved: true });
        next();
      },
    );
  }

  function goForward(): void {
    const goNext = () => (stepIndex === STEPS.length - 1 ? setIsReady(true) : setStepIndex(stepIndex + 1));
    if (stepIndex === 0 || stepIndex === 3) save(goNext);
    else if (stepIndex === 1) run(() => setOwnerMode(mode), goNext);
    else goNext();
  }

  const canContinue =
    (stepIndex !== 0 || [profile.display_name, profile.pronoun_subject, profile.pronoun_object].every((v) => v.trim())) &&
    (stepIndex !== 4 || !isRulesStepPending(rulesDraft));
  const step = STEPS[stepIndex] ?? STEPS[0];
  const nextTitle = STEPS[stepIndex + 1]?.title; // the rail already names the next step
  const firstName = profile.display_name.trim().split(/\s+/)[0] || "you";
  const setProfile = (changed: ProfileBody) => setDraft({ status: "ready", profile: changed, isSaved });

  return (
    <div className="onboarding">
      <nav className="step-rail" aria-label="Setup steps">
        <ol>
          {STEPS.map((each, index) => (
            <li key={each.title}>
              <button
                type="button"
                aria-current={!isReady && index === stepIndex ? "step" : undefined}
                className={index < stepIndex || isReady ? "step-rail__step step-rail__step--done" : "step-rail__step"}
                disabled={busy || (index > 0 && !isSaved)}
                onClick={() => {
                  setIsReady(false);
                  setStepIndex(index);
                }}
              >
                <span className="step-rail__number" aria-hidden="true">
                  {index < stepIndex || isReady ? "✓" : index + 1}
                </span>
                {each.title}
              </button>
            </li>
          ))}
        </ol>
        <div className="demo-owner">
          <p>Just want to try it?</p>
          <button
            type="button"
            className="button button--quiet"
            disabled={busy || rulesDraft.isSending}
            onClick={() => run(() => discardUnconfirmedRules(rulesDraft, setRulesDraft).then(applyDemoOwner), onFinished)}
          >
            Use the demo owner
          </button>
          <p className="muted">Fills in everything with the setup of Aditya, a made-up demo owner with contacts and rules already in place.</p>
        </div>
      </nav>
      <section className="onboarding__body" aria-labelledby="step-heading">
        {isReady ? (
          <div className="ready">
            <h1 id="step-heading" className="step-heading">
              {firstName}&apos;s AI assistant is ready
            </h1>
            <ul className="ready__summary">
              <li>
                Answers calls for {profile.display_name}.
              </li>
              <li>Starts in {MODE_LABELS[mode]} mode. You can change it from your phone any time.</li>
              <li>Riders are told: {profile.delivery_instructions}</li>
            </ul>
            <button type="button" className="button button--primary" disabled={busy} onClick={() => run(() => discardUnconfirmedRules(rulesDraft, setRulesDraft).then(completeSetup), onFinished)}>
              Start calling
            </button>
          </div>
        ) : (
          <>
            <p className="step-count">
              Step {stepIndex + 1} of {STEPS.length}
            </p>
            <h1 id="step-heading" className="step-heading">
              {step.heading}
            </h1>
            {stepIndex === 0 && <AboutYou profile={profile} onChange={setProfile} />}
            {stepIndex === 1 && (
              <>
                <p className="muted step-lede">It talks to every caller to work out who they are and how much they need you. Your mode sets the bar.</p>
                <ModesGrid mode={mode} onModeChange={setMode} pronounObject={profile.pronoun_object} />
              </>
            )}
            {stepIndex === 2 && <Vips />}
            {stepIndex === 3 && <Deliveries profile={profile} onChange={setProfile} />}
            {stepIndex === 4 && <Rules draft={rulesDraft} onDraftChange={setRulesDraft} />}
            <div className="step-actions">
              {stepIndex > 0 && (
                <button type="button" className="button button--quiet" disabled={busy} onClick={() => setStepIndex(stepIndex - 1)}>
                  Back
                </button>
              )}
              <button type="button" className="button button--primary" disabled={busy || !canContinue} onClick={goForward}>
                {nextTitle ? "Continue" : "Finish"}
              </button>
            </div>
          </>
        )}
        {error && <p role="alert" className="error">{error}</p>}
      </section>
    </div>
  );
}
