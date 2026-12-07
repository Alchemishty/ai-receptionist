import { createLocalAudioTrack, type LocalAudioTrack } from "livekit-client";

/** Prepare browser AEC before joining a room can trigger speaker playback. */
export async function prepareMicrophone(): Promise<LocalAudioTrack> {
  const track = await createLocalAudioTrack({
    echoCancellation: true,
    noiseSuppression: true,
    autoGainControl: true,
    voiceIsolation: false, // Enhanced isolation is reserved for the optional worker stage.
  });
  try {
    const media = track.mediaStreamTrack;
    // Chrome supports string AEC modes; pinned TypeScript DOM/LiveKit types still
    // declare boolean modes. Keep that compatibility assertion at this API boundary.
    const modes = media.getCapabilities?.().echoCancellation as readonly (boolean | string)[] | undefined;
    if (modes?.includes("remote-only")) {
      await media.applyConstraints({
        echoCancellation: { ideal: "remote-only" },
      } as unknown as MediaTrackConstraints);
    }
    const effective = media.getSettings().echoCancellation as boolean | string | undefined;
    if (effective !== true && effective !== "remote-only" && effective !== "all") {
      throw new Error("Echo cancellation is unavailable. Try another browser.");
    }
    return track;
  } catch (error: unknown) {
    track.stop();
    throw error;
  }
}
