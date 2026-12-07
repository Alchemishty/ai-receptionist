"use client";
// About you (redesign spec §6, step 1): name, pronouns and the greeting callers will hear,
// playable in the call voice.
import { useEffect, useState } from "react";

import { previewGreeting, type ProfileBody } from "@/api/onboarding";
import { SpeakButton } from "@/app/SpeakButton";
import { describeLoadError } from "@/app/traces/TraceList";

const PREVIEW_DEBOUNCE_MS = 400;
export const PRONOUNS = [
  { label: "he / him", subject: "he", object: "him" },
  { label: "she / her", subject: "she", object: "her" },
  { label: "they / them", subject: "they", object: "them" },
] as const;

export function AboutYou({ profile, onChange }: { profile: ProfileBody; onChange: (profile: ProfileBody) => void }) {
  const [preview, setPreview] = useState<{ text: string } | { error: string } | null>(null);
  const isComplete = [profile.display_name, profile.pronoun_subject].every((v) => v.trim());

  useEffect(() => {
    if (!isComplete) return;
    let isCurrent = true;
    const timer = setTimeout(() => {
      // No separate spoken-name field: the greeting says the display name, as saving does.
      previewGreeting({ ...profile, spoken_name: profile.spoken_name || profile.display_name, caller_name: null }).then(
        (result) => {
          if (isCurrent) setPreview(result);
        },
        (error: unknown) => {
          if (isCurrent) setPreview({ error: describeLoadError(error) });
        },
      );
    }, PREVIEW_DEBOUNCE_MS);
    return () => {
      isCurrent = false;
      clearTimeout(timer);
    };
  }, [profile, isComplete]);

  function set(field: keyof ProfileBody, value: string): void {
    onChange({ ...profile, [field]: value });
  }

  return (
    <div className="form-grid">
      <label className="field">
        <span>Your name</span>
        <input type="text" value={profile.display_name} maxLength={200} placeholder="Aditya Kulkarni" onChange={(event) => set("display_name", event.target.value)} />
      </label>
      <div className="field" role="group" aria-labelledby="pronouns-label">
        <span id="pronouns-label">Pronouns</span>
        <div className="segmented">
          {PRONOUNS.map((option) => (
            <button
              key={option.label}
              type="button"
              aria-pressed={profile.pronoun_subject === option.subject}
              onClick={() => onChange({ ...profile, pronoun_subject: option.subject, pronoun_object: option.object })}
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>
      <div className="greeting-card" aria-live="polite">
        <p className="greeting-card__label">Callers will hear</p>
        {!isComplete && <p className="muted">Fill in the fields above to hear the greeting.</p>}
        {isComplete && preview !== null && "text" in preview && (
          <>
            <p className="greeting-card__text">“{preview.text}”</p>
            <SpeakButton text={preview.text} label="Play greeting" />
          </>
        )}
        {isComplete && preview !== null && "error" in preview && <p role="alert" className="error">{preview.error}</p>}
      </div>
    </div>
  );
}
