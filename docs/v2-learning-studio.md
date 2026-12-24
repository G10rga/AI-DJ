# V2 Learning Studio

Open [the local studio](http://127.0.0.1:8000/studio). Choose two different songs and generate a comparison. Processing runs in the existing worker queue. Reopen a session to resume listening. Cancel stops a queued or running job. Retry creates a new job.

## Listen and vote

The two 36-second clips are randomly assigned to A and B. Both place the bass exchange at 18 seconds. Switch A/B during playback or select Replay handoff to begin six seconds earlier. Tag problems separately for each clip. Play both, then choose one verdict. A saved verdict is final and reveals the techniques and incoming cues. Both good and both bad count separately and neither creates a winner.

An alternate technique comparison uses the same four-stem placement as standard V2. The reference comparison can change cues. A personal model chooses among eligible techniques on the standard placement. Identical performances, failed timing or level checks, and incompatible placements cannot be voted on. Encoded audio must match within 0.3 LU and stay at or below -1 dBTP.

## Train

Six decisive technique comparisons across three ordered song pairs unlock Train personal model. The local estimator learns a global relative technique preference. It does not infer preferences from tags, model comparisons, legacy votes or playback. The accuracy estimate holds out both songs of each test pair when possible. The latest fit is available only in Personal model comparisons. Standard V2 stays unchanged.

For reference learning, add original songs to the library, choose a DJ recording and append the originals in order, including repeats. Import and align prepares unreviewed suggestions. Listen and annotate opens the selected set in the reference editor. Mark only reviewed transitions for inclusion. Unknown styles can remain blank. Train from included reviews publishes a versioned training snapshot through the existing Learning queue. Reference model comparisons use the V2 cue ranker fitted from that snapshot. See [V2 ranking](playlist-v2.md) for the difference between this model and the neural checkpoint.

Measure DJ techniques analyzes the included reviews of the selected reference set stem by stem. It takes about 15 minutes for 26 transitions on an RX 5700, and much longer on CPU. Finished transitions are cached. See [Measured DJ handoffs](playlist-v2.md#measured-dj-handoffs).

## Compare with Spotify Mix

1. Under **AI-DJ V2 against Spotify Mix**, open **Start a Spotify comparison** and list the songs in order, or load a saved playlist. Eleven songs give ten pairs.
2. In Spotify, make a playlist with the same songs and versions in the same order. Turn on Mix and leave it on Auto.
3. Generate the comparisons. Each takes several minutes.
4. Judge each pair. Without a recording, play the V2 clip here and the same transition in Spotify, then score both. With your own recording of the Spotify playlist, both versions play as unlabeled A/B clips.

A recording needs at least 30 seconds before and after each transition. The app finds the transitions itself and reports a pair it cannot find. Spotify's terms restrict recording its playback. AI-DJ does not record or connect to Spotify.

The panel reports how often V2 was at least as good, the likely range, reported problems and results by technique. Pairs V2 cannot mix count against it. Blind and side-by-side results stay separate and never train the personal model.

Verdicts, models and job provenance stay in the local database. The listening MP3s live in the worker job folders under the data root's tmp directory. Preserve those folders when backing up or cleaning the workspace.
