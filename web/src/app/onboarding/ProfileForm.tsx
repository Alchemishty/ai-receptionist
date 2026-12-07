"use client";
// The owner profile, with a live greeting preview from the call's own greeting function
// (debounced 400 ms) and ▶ previews of the owner's name and the greeting in the call voice.
import { useEffect, useState } from "react";

import { ApiError } from "@/api/client";
import { getProfile, previewGreeting, saveProfile, type ProfileBody } from "@/api/onboarding";
import { REAL_DATA_REMINDER } from "@/app/DemoBanner";
import { SpeakButton } from "@/app/SpeakButton";
import { describeLoadError } from "@/app/traces/TraceList";

const PREVIEW_DEBOUNCE_MS = 400;
const EMPTY: ProfileBody = {
  display_name: "",
  spoken_name: "",
  pronoun_subject: "",
  pronoun_object: "",
  assistant_name: "-",
  delivery_instructions: "",
  delivery_faq: "",
};
const FIELDS = [
  ["display_name", "Display name", "Asha Rao"],
  ["pronoun_subject", "Pronoun (subject)", "she / he / they"],
  ["pronoun_object", "Pronoun (object)", "her / him / them"],
  ["delivery_instructions", "Delivery instructions", "Where couriers should leave parcels"],
] as const;

type Loaded = { status: "loading" } | { status: "ready"; isNew: boolean } | { status: "failed"; message: string };

export function ProfileForm() {
  const [loaded, setLoaded] = useState<Loaded>({ status: "loading" });
  const [form, setForm] = useState<ProfileBody>(EMPTY);
  const [preview, setPreview] = useState<{ text: string } | { error: string } | null>(null);
  const [save, setSave] = useState<{ isSending: boolean; message: string | null; error: string | null }>({
    isSending: false,
    message: null,
    error: null,
  });

  useEffect(() => {
    getProfile().then(
      (profile) => {
        setForm({
          display_name: profile.display_name,
          spoken_name: profile.spoken_name,
          pronoun_subject: profile.pronoun_subject,
          pronoun_object: profile.pronoun_object,
          assistant_name: profile.assistant_name,
          delivery_instructions: profile.delivery_instructions,
          delivery_faq: profile.delivery_faq,
        });
        setLoaded({ status: "ready", isNew: false });
      },
      (error: unknown) => {
        if (error instanceof ApiError && error.error === "owner_profile_missing") setLoaded({ status: "ready", isNew: true });
        else setLoaded({ status: "failed", message: describeLoadError(error) });
      },
    );
  }, []);

  const isComplete = FIELDS.every(([key]) => form[key].trim() !== "");
  useEffect(() => {
    if (!isComplete) return;
    let isCurrent = true;
    const timer = setTimeout(() => {
      previewGreeting({ ...form, spoken_name: form.spoken_name || form.display_name, caller_name: null }).then(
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
  }, [form, isComplete]);

  if (loaded.status === "loading") return <p className="muted">Loading the owner profile…</p>;
  if (loaded.status === "failed") return <p role="alert" className="error">Profile unavailable: {loaded.message}</p>;

  function submit(): void {
    setSave({ isSending: true, message: null, error: null });
    saveProfile({ ...form, spoken_name: form.spoken_name || form.display_name }).then(
      () => {
        setSave({ isSending: false, message: "Saved.", error: null });
        setLoaded({ status: "ready", isNew: false });
      },
      (error: unknown) => setSave({ isSending: false, message: null, error: describeLoadError(error) }),
    );
  }

  return (
    <form
      className="profile-form"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <p className="muted">{REAL_DATA_REMINDER}</p>
      {loaded.isNew && <p className="muted">No owner profile yet: these answers create it.</p>}
      {FIELDS.map(([key, label, placeholder]) => (
        <div key={key} className="profile-form__field">
          <label>
            {label}
            <input
              type="text"
              value={form[key]}
              maxLength={200}
              placeholder={placeholder}
              onChange={(event) => setForm({ ...form, [key]: event.target.value })}
            />
          </label>
        </div>
      ))}
      <label>
        Delivery FAQ
        <textarea value={form.delivery_faq} maxLength={2000} onChange={(event) => setForm({ ...form, delivery_faq: event.target.value })} />
      </label>
      <fieldset className="greeting-preview">
        <legend>Greeting preview</legend>
        {!isComplete && <p className="muted">Fill in every field above to preview the greeting.</p>}
        {isComplete && preview !== null && "text" in preview && (
          <p>
            <span>{preview.text}</span> <SpeakButton text={preview.text} label="Play greeting" />
          </p>
        )}
        {isComplete && preview !== null && "error" in preview && (
          <p role="alert" className="error">
            {preview.error}
          </p>
        )}
      </fieldset>
      <button type="submit" disabled={save.isSending}>
        {save.isSending ? "Saving…" : "Save profile"}
      </button>{" "}
      {save.message !== null && <span className="muted">{save.message}</span>}
      {save.error !== null && (
        <p role="alert" className="error">
          {save.error}
        </p>
      )}
    </form>
  );
}
