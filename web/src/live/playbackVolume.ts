// How loud the receptionist plays in the tab. On speakers, half volume gives the browser's
// echo canceller less of the receptionist's own voice to remove from the microphone (the
// greeting's echo was being transcribed as caller words). A page can't change the system
// volume, only its own playback.

export const SPEAKER_VOLUME = 0.05;
export const HEADPHONE_VOLUME = 1;

// Output labels that mean the sound goes into the caller's ears, not the room.
const HEADPHONE_LABEL = /head(phone|set)|ear(phone|pod)|airpods|buds/i;

/** The playback volume for the current audio outputs. Chrome names the output in use
 * "Default - <device>". Without labels (no permission yet) or outputs (Safari, Firefox),
 * assume speakers: too quiet on headphones is better than echo on speakers. */
export function playbackVolumeFor(outputs: readonly MediaDeviceInfo[]): number {
  const audioOutputs = outputs.filter((device) => device.kind === "audiooutput");
  const inUse = audioOutputs.find((device) => device.deviceId === "default") ?? audioOutputs[0];
  return inUse !== undefined && HEADPHONE_LABEL.test(inUse.label) ? HEADPHONE_VOLUME : SPEAKER_VOLUME;
}

/** The playback volume now; speaker volume when the devices can't be listed. */
export async function currentPlaybackVolume(): Promise<number> {
  try {
    return playbackVolumeFor(await navigator.mediaDevices.enumerateDevices());
  } catch {
    return SPEAKER_VOLUME;
  }
}
