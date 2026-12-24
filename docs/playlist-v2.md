# AI-DJ V2 audition guide

In Playlist Studio, choose **New playlist**, select **AI-DJ V2** under **Mix engine**, add songs in order and press **Mix**. The engine is saved when the project is created. Existing playlists keep Classic. Start a second playlist with the same song order for a comparison.

## What to listen for

Listen from at least eight bars before the transition. Check whether the vocal finishes naturally, the new rhythm enters gradually, the bass stays steady through the exchange and the next phrase lands where expected. Listen again at matched playback volume. A technically ready result still needs a listening decision.

## What automatic mode does

The planner looks for eight consecutive beats with low estimated vocal activity on both tracks around a downbeat. It prefers nearby section changes, then writes gradual deck gains and a two-beat bass exchange. A quiet gap can occur inside a lyric. If that happens, set the vocal ending manually. Missing vocal measurements do not count as silence.

V2 automatic in the editor recalculates curves after a cue change. An explicit preset or drawn curve takes control of the handoff. Reset to Auto clears manual transition settings.

The engine checks the original and time-stretched beat maps. A retry favors a different source window when the original detection is unreliable. Once timing passes, it measures stereo RMS on each beat of the rendered transition. Two consecutive beats below -65 dBFS or more than 12 dB below the median, or two beats more than 8 dB above it, trigger review and a retry if available. These initial thresholds may flag intentional breaks. A draft is available for inspection when Mix produces audio that cannot pass validation.

## Musical intelligence

Both V2 modes estimate the arrangement from the corrected downbeats, beat-level energy and bass, section markers and observed vocal activity. The waveform's top band shows estimated vocal phrases. Nearby vocal detections separated by up to 2.25 bars are grouped to protect pauses inside a line. A detected ending needs a full bar of observed low activity for support. A manual outgoing ending overrides automatic grouping while the exchange still needs eight quiet beats on both decks.

Section labels describe local estimates of intro, groove, breakdown, build, drop and outro. Low-confidence passages can remain unknown. Green ticks indicate recurring phrase boundaries. Each of 8, 16 and 32 bars needs at least two supporting changes and a clear lead over competing offsets. A missing shared pattern leaves the planner free to use other evidence.

Automatic placement considers both songs' section changes, energy, phrase boundaries and the incoming role. The editor shows the selected roles and any shared period. Diagnostics include source exchange times and scores. The job evidence stores the full per-track map. These estimates do not constitute human annotations or training examples.

## DJ technique library

Open a transition and choose **Mix technique**. V2 automatic finds a placement first, then selects a performance. To compare techniques at the same placement, leave both cues and overlap unchanged. To search more widely, clear one or both cue fields. Choose **Save and prepare**. A technique that lacks a safe placement needs review. The last playable preview may belong to a previous revision.

| Technique | When V2 uses it | What changes |
| --- | --- | --- |
| Phrase exchange | Standard handoff, including the reviewed eight-bar Armand into Gaskin join | Gradual deck entrance and a two-beat bass exchange |
| Progressive EQ blend | At least eight bars, automatically preferred on longer overlaps | Highs enter before the incoming mids open and the outgoing mids recede |
| Percussion layering | Four stems, at least four bars, favored for intros and outros | Incoming drums lead, with bass and melodic backing held back |
| Vocal to instrumental | Four stems, supported or manually marked outgoing vocal ending, quiet incoming backing | Hold the outgoing vocal while easing back its accompaniment |
| Breakdown to drop | Outgoing breakdown or build with an incoming drop and at least two bars of lead time | Open the incoming filter gradually and land the bass on the drop |
| Harmonic blend | Matching estimated keys and similar pitch profiles over eight or more bars | Let melodic layers overlap with gentler midrange cuts, without pitch shifting |

Auto prioritizes a supported drop, then a vocal ending, then percussion for intros or outros. For sixteen or more bars it chooses harmonic or progressive blending. Otherwise it keeps Phrase exchange. Placement scores describe the cue search before the performance is applied. Diagnostics show the requested and applied technique, eligible alternatives at the exchange, and the reason for selection. Drawn curves override deck automation. The older stereo presets remain separate.

## Four stems

Choose **AI-DJ V2 / four stems** on a new playlist. Automatic joins use local HDemucs inference on the warped overlaps. Incoming percussion leads the instrumental backing. Bass and vocal gains change independently around the selected downbeat. The original separation residual remains audible, so some vocal or bass leakage is possible. The preview and full mix use the same processed stereo decks.

Drawn automation in four-stem automatic mode controls the decks after separation. Choosing a named stereo preset explicitly bypasses separation on that join. Use V2 automatic to restore it. The plain-fade comparator is unavailable for processed decks. Standard V2 remains stereo. Both modes use Smart Reorder, described below. Playback does not train a model.

The timeline environment needs torch, torchaudio and soundfile. The worker loads [HDemucs](https://download.pytorch.org/torchaudio/models/hdemucs_high_trained.pt) from `separation/models/hdemucs_high_trained.pt` under the data root. It checks the pinned SHA-256 before strict tensor-only loading. The model runs on the GPU when the DirectML runtime below is installed, otherwise on CPU, where it can take several minutes per transition including timing validation and retries. The plan records which runtime was used.

To enable the GPU on Windows, create a Python environment at `separation/gpu-venv` under the data root with `numpy` and `onnxruntime-directml` (tested with 1.24.4 on an RX 5700). Then run `python -m scripts.setup_gpu_stems <data root>` once with the timeline environment's Python. It converts the pinned checkpoint. Every GPU run checks file hashes and a stored reference result first. If that fails, the job continues on the CPU.

## Render checks and repair

After timing passes, V2 measures each processed deck and their summed stereo mix at the planned beats. A sustained level failure, a sustained low-end buildup or a sample jump over 0.6 at the overlap boundary blocks a clean export. Bass buildup requires two consecutive beats with both bass parts audible and the summed 35-155 Hz band more than 4 dB above the stronger part and 3 dB above the overlap median.

For automatic performances V2 tries one additional render per placement. It can lower a surge by up to 4 dB, raise a dip by up to 3 dB within the gain limit, or trim low EQ by up to 4 dB around a buildup. It keeps the change only if the affected joins pass without new warning categories. Otherwise it restores the prior mix. Abrupt edges and unresolved failures use the existing bounded placement retries. Manual presets, explicit techniques and custom automation are excluded from automatic curve changes. The original and trial controls and measurements are recorded in transition diagnostics.

**Listen closely** marks advisory evidence. Repeated low-frequency attack offsets may indicate overlapping kicks. Estimated vocal activity and chroma disagreement may indicate competing vocals or pitched parts. A high stem reconstruction residual can indicate separation problems. These are heuristics, not proof of a defect. They do not block export, rewrite a performance or create training examples. Times in the editor are relative to the start of the overlap. Saved report beat indices start at zero.

## Experimental DJ cue ranking

On **Learning**, train from included reviews to publish a versioned dataset. In Playlist Studio create a new playlist, choose a V2 engine and select that snapshot under **DJ cue ranking** before pressing **Mix**. Standard V2 remains selected by default. Pick the same song order in a separate Standard V2 playlist for a comparison.

Creating the experimental project fits a small ridge regression on the selected dataset's centered spectral summaries and song durations. This model is separate from the neural checkpoint on Learning. The project stores its coefficients, data hashes, split and evaluation. If included reviews change, create a new project with a current snapshot. Existing exports remain available.

The regression predicts the entry and exit fractions for both tracks and log overlap. A distance penalty of at most 0.12 adjusts the ranking of safe automatic placements. Explicit transition settings bypass it. The technique library, timing and quality checks remain in force. See transition diagnostics for predicted positions and placement cost. No voting or training happens on playback.

The held-out evaluation compares predictions with the mean of the training targets. It measures imitation on unseen songs from the same recording. It does not measure listening quality. The HouseMixN3 snapshot contains no technique labels, and older comparison features do not map directly to V2 stem settings. This experiment does not learn technique choices or personalized curves.

## Measured DJ handoffs

On the Studio page, **Measure DJ techniques** separates the DJ recording and both originals at every included review. **What the DJ did** lists the result for each transition, including the reason when it stays unclear. These are automatic estimates. They do not edit reviews or count as human labels.

The same job fits where in a song's structure the DJ leaves and enters. Each side is tested on held-out songs and may only influence V2 if it beats a model that knows nothing but the position in the song. A measurement with at least one passing side appears under **DJ cue ranking** for a new V2 playlist, with the same cap of 0.12. If the reviews change, measure again.

On HouseMixN3 the exit side passes narrowly and the entry side does not. No transition received a technique label. See [the results](superpowers/plans/2026-12-24-dj-handoff-learning.md).

## Advanced quality correction

After the level pass, an automatic V2 join with repeated low-frequency attack offsets, possible vocal overlap or contrasting pitch profiles can trigger two extra renders. They reduce the supporting deck's low or mid EQ by up to 5 or 10 dB on the flagged beats. Before the exchange the supporting deck is incoming. Afterwards it is outgoing. Solo endpoints and beat maps stay fixed.

The selector requires a strict reduction in flagged beat and problem combinations. It rejects a new issue, a beat energy change over 3 dB or a bass drop over 5 dB. The best acceptable changes are rendered together and checked again. Failed trials restore the previous audio. The editor reports adjustments and trial diagnostics. Manual techniques and custom curves bypass this correction.

A separate check flags individual beats with high separation residual power relative to the source. It remains advisory. Neither a reduced warning count nor a low residual proves a transition sounds better.

## Full-set intelligence

Choose an **Energy goal** next to **Smart Reorder**: *Warm up, peak, then ease off*, *Keep building*, *Hold the groove* or *Wind down*. Smart Reorder never changes the playlist by itself. It proposes an order with each song's relative energy, the goal's target at that position and the techniques V2 predicts for the checked route. **Apply order** saves it as a new revision.

Energy is a relative estimate within the playlist. It combines the upper-quartile beat loudness, the bass share of the louder beats, the median beat-to-beat spectral change, the share of beats near peak level and tempo. Songs without beat measurements stay at the middle and are marked unmeasured. A route score combines distance from the energy goal, energy jumps, tempo stretch, Camelot key distance between the estimated keys and the best entrance cost for each new pair. A song that directly follows another copy of itself is penalized. Hold the groove uses energy jumps without a target curve.

The opener stays first. A saved transition keeps its two songs together and in the same direction, including repeated songs, and applying the order moves the saved settings with them. The selected goal carries the most weight. The current order is scored and checked on the same terms, so a suggestion has to beat it, and **Apply order** stays disabled when the current order wins. Routes are ranked by energy, key and tempo first. The top four then receive an entrance search with the project's own pair planner, Classic or V2. A pair with no placement is excluded and the search moves to the next routes. V2 is strict about vocal gaps, so many pairs of vocal songs have no placement. The best fully playable route is planned as a whole set. If the continuous plan fails at a join, that pair is excluded and the next route is checked, up to five times. The first route that plans is offered. Otherwise the current order is kept and the reason is shown with the skipped pairs. Pair exclusions apply only to that proposal. Experimental DJ cue ranking is not applied during this check.

In a V2 set, automatic techniques avoid repeating the previous join when another eligible technique is available. Earlier joins weigh less. Breakdown to drop and Vocal to instrumental are never traded for variety, and manual technique choices are unchanged. A single transition still uses its usual choice. Diagnostics note when a technique was chosen for variety. The transition list and the Full set panel show the actual technique sequence after a mix.

These are heuristics, not a trained preference model. Energy, key and route scores describe measurements, not how the set feels. Listen to the result before exporting.
