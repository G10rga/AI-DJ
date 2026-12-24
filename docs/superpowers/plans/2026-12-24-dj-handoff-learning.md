# Phase 6: learning from reviewed DJ handoffs

Goal: a larger measured DJ dataset, technique labels, better cue prediction, and a model that beats the baseline.

## What was built (2026-12-24)

- `backend/app/playlist/dj_stems.py` (`dj-stem-attribution-1`): locates both originals inside the DJ recording, separates recording and originals into four stems, fits per-beat stem gains for each deck, and compares them with the exact curves V2 performs. It abstains when a song is not located, the originals do not explain the recording, two techniques fit equally well, or a technique that was ruled out fits as well. Estimates are cached under `cache/dj-stems` and pinned to the review, recording, originals and engine code. They never edit a review.
- `backend/app/playlist/cues.py` (`dj-cue-density-1`): a positive-only density over a song's own bars. Other bars only normalize. Feature set and ridge are chosen inside each fold, and held-out transitions share no song with training.
- `backend/app/playlist/dj_training.py` (`dj-handoff-model-1`): the Studio measurement job, the model snapshot and the capped nudge (0.12) in V2 ranking. A side only acts if the lower end of its 90% interval beats the position-only baseline.
- Four-stem separation runs on the GPU through DirectML when installed and falls back to the CPU. Regular four-stem mixes use it too.

## Results

**Technique detector, known answers.** V2 techniques rendered on real songs, encoded to MP3, saved cues deliberately off by 0.7-0.9 s. After the first 22 cases one rule was added (ruled-out techniques still compete). The next 19 cases, on other pairs, were not used for that change: 6 right, 13 abstained, 0 wrong. Without the rule the same 19 give 7 right and 1 wrong. It mostly recognizes the progressive blend and never confirmed a phrase exchange, because that is nearly identical to percussion layering in these curves. The handoff time was within 1.6 s in 39 of 41 cases. The other two were 18-19 s off.

**HouseMixN3.** 26 included reviews: 5 have a song that could not be located, 6 are not explained well enough by the two originals, 11 do not resemble a V2 technique, and 4 fit two techniques equally. That is 0 technique labels, so no technique-choice model was trained. The thresholds were not loosened to create labels.

**Cue model.** Held-out, song-disjoint. Gain is in bits over a position-only model.

| Side | Examples | Gain | 90% interval | Median rank of the DJ's bar (baseline) | Used |
| --- | --- | --- | --- | --- | --- |
| Leaving a song | 23 | +0.35 | +0.02 to +0.69 | 87% (64%) | Yes |
| Entering a song | 24 | +0.08 | -0.18 to +0.35 | 76% (75%) | No |

With handoffs simulated from the position-only model, the exit gate passed in 1.25% of 400 runs and none reached the real gain. The result is still fragile: the gain stays positive when any one transition is dropped, but the gate then fails in 13 of 23 cases. The median error in seconds is worse than the baseline (45 s against 37 s), so the model ranks bars rather than pinpointing one. 15 exits use a measured handoff. The rest use the middle of the reviewed overlap. All of it is one DJ and one recording.

On 30 test pairs the exit model changed the chosen transition in 4. Nobody has listened to those yet.

## Limits and next data

- More reviewed transitions need more of the original songs. In the four other mixes only about 7 owned songs matched strongly and no two were adjacent.
- Saved positions that look wrong by several seconds: transitions 19/20 (Gotta Let You Go, 7.6 s) and 21/22 (Mr. Belt & Wezol, 5.6 s), and probably the entry of Most Precious Love in transition 3 (11.4 s). They are reported, not changed.
- Tests: `tests/test_playlist_dj_learning.py`.
