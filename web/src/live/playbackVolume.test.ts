import { describe, expect, it } from "vitest";

import { HEADPHONE_VOLUME, playbackVolumeFor, SPEAKER_VOLUME } from "./playbackVolume";

function output(label: string, deviceId = "default"): MediaDeviceInfo {
  return { kind: "audiooutput", deviceId, label, groupId: "", toJSON: () => ({}) } as MediaDeviceInfo;
}

describe("playbackVolumeFor", () => {
  it.each(["Default - AirPods Pro", "Default - External Headphones", "Default - Jabra Evolve2 Headset", "Default - Galaxy Buds2"])(
    "plays full volume on %s (fails if headphone users get half volume)",
    (label) => {
      expect(playbackVolumeFor([output(label)])).toBe(HEADPHONE_VOLUME);
    },
  );

  it.each(["Default - MacBook Pro Speakers", "Default - DELL U2720Q (DisplayPort)", ""])(
    "plays half volume on '%s' (fails if speakers or an unnamed output stay loud enough to echo)",
    (label) => {
      expect(playbackVolumeFor([output(label)])).toBe(SPEAKER_VOLUME);
    },
  );

  it("judges the output in use, not other plugged-in devices (fails if idle headphones raise speaker volume)", () => {
    const devices = [output("AirPods Pro", "airpods-id"), output("Default - MacBook Pro Speakers")];
    expect(playbackVolumeFor(devices)).toBe(SPEAKER_VOLUME);
  });

  it("assumes speakers when no outputs are listed (fails if Safari/Firefox callers play at full volume)", () => {
    expect(playbackVolumeFor([])).toBe(SPEAKER_VOLUME);
  });
});
