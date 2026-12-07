"""Build-time only: fetch the pinned turn-detector model files into the runtime user's
Hugging Face cache, so no call ever downloads a model (Plan 3d Task 7). The SDK's own
inference runner loads the English model too, so both are cached. Silero ships in its wheel."""

from livekit.plugins.turn_detector.english import _EUORunnerEn
from livekit.plugins.turn_detector.multilingual import _EUORunnerMultilingual

for runner in (_EUORunnerMultilingual, _EUORunnerEn):
    runner._download_files()
print("turn-detector model files cached")
