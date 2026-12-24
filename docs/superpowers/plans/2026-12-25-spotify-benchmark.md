# Phase 9: AI-DJ V2 against Spotify Mix

Goal: measure how often V2 is at least as good as Spotify's automatic Mix on the same song pairs, and find what to fix.

## Decisions

- Spotify audio is never fetched or recorded by AI-DJ. The owner either supplies a recording (blind A/B) or listens in Spotify (side-by-side scorecard). Spotify's terms restrict recording, so that choice stays with the owner.
- Blind and side-by-side verdicts are counted separately. Neither trains the personal model.
- A pair V2 cannot mix counts against V2. It is not dropped.
- When V2's beat check is only unsure, the owner hears the unrepaired draft, as in a playlist. The page reports those pairs separately after the verdict. A confirmed beat mismatch or failed level check still counts as no mix. Exports and technique comparisons keep the full check.
- Each ordered pair counts once per method, with the latest verdict. A new V2 version starts a new tally.
- No conclusion is suggested below 10 pairs. The interval shown is a 90% Wilson interval.
- Both blind clips are 36 seconds, share a 16 kHz bandwidth, are matched within 0.3 LU and become mono together if either is mono.

## Implementation

- `backend/app/playlist/benchmark.py`: finds a pair in a recording by onset correlation, renders the clips and summarizes verdicts.
- `backend/app/playlist/studio.py`: `mix_clip` and `finish` are shared with the existing comparisons. New `POST /api/v1/studio/benchmark`. One recording serves every neighbouring pair in the list.
- Tests: `tests/test_playlist_benchmark.py`.

## Checks

On 8 known transitions in 6 saved Classic mixes, the locator was within 3.7 s (median 0.8 s). True songs matched at 0.84 or higher. With the order reversed or a wrong song, at least one side scored 0.50 or lower, and the threshold is 0.60. These were mixes made by AI-DJ. No Spotify recording has been tested yet, and Spotify may place its transition differently inside the clip, so the two transitions line up only approximately.

Seven real pairs were run through the full comparison without creating jobs. One used an older AI-DJ mix in place of a Spotify recording: the transition was found within 1.2 s and both clips measured -15.0 LUFS. V2 confirmed 2 pairs, was unsure about the beats on 4 and found no placement for 1. In 22 recent unsure attempts the largest median beat offset was 14 ms. Every one had an unconfirmed downbeat check, so the doubt is mostly about which beat starts the bar. The check also tolerates no extra detected beats. Whether that check is too strict is a listening question. It was not changed.

The page itself has not been checked in a browser.

## Still open

The comparison itself: the owner has to judge pairs. Fixing recurring weaknesses follows from those verdicts.
