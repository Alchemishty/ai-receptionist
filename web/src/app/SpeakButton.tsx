"use client";
// ▶: how the call voice says `text`. The audio is fetched each time, played through one
// <audio> element and its object URL revoked when playback ends; nothing else keeps a copy.
import { useEffect, useRef, useState } from "react";

import { previewSpeech } from "@/api/memory";
import { describeLoadError } from "@/app/traces/TraceList";

type Props = { text: string; label?: string };

export function SpeakButton({ text, label = "Play" }: Props) {
  const audio = useRef<HTMLAudioElement>(null);
  const objectUrl = useRef<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function release(): void {
    if (objectUrl.current !== null) URL.revokeObjectURL(objectUrl.current);
    objectUrl.current = null;
  }
  useEffect(() => release, []);

  function play(): void {
    setIsLoading(true);
    setError(null);
    previewSpeech(text).then(
      (blob) => {
        setIsLoading(false);
        const element = audio.current;
        if (element === null) return;
        release();
        objectUrl.current = URL.createObjectURL(blob);
        element.src = objectUrl.current;
        element.play().catch((failure: unknown) => {
          release(); // a refused play (autoplay policy) never reaches `ended`
          setError(describeLoadError(failure));
        });
      },
      (failure: unknown) => {
        setIsLoading(false);
        setError(describeLoadError(failure));
      },
    );
  }

  return (
    <span className="speak">
      <button type="button" disabled={isLoading || text.trim() === ""} onClick={play} aria-label={`${label}: ${text}`}>
        {isLoading ? "…" : "▶"}
      </button>
      <audio ref={audio} onEnded={release} hidden />
      {error !== null && (
        <span role="alert" className="error">
          {" "}
          {error}
        </span>
      )}
    </span>
  );
}
