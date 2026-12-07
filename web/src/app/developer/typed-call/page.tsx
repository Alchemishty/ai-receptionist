"use client";
// Developer › Typed call: the receptionist by typing, through the same brain (web design §5.4a).
// Testers get voice only (redesign spec §2); this is for testing without a microphone.
import { useState } from "react";

import { NumberPicker } from "@/app/simulator/NumberPicker";
import { TypedCall } from "@/app/simulator/TypedCall";

export default function TypedCallPage() {
  const [number, setNumber] = useState("");
  const [isCallActive, setIsCallActive] = useState(false);
  return (
    <div className="panel">
      <h1 className="section-title">Typed call</h1>
      <NumberPicker number={number} onChange={setNumber} disabled={isCallActive} />
      <TypedCall number={number} onCallActive={setIsCallActive} />
    </div>
  );
}
