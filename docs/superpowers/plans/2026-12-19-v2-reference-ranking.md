# Experimental V2 reference ranking

1. Use the Learning page's immutable, included review datasets. Validate the current review fingerprint, pinned manifest and dataset hashes. Fit a regularized regression model on the existing spectral and duration features. Evaluate normalized cue and overlap errors against the training mean using source-disjoint holdout.
2. Keep training and validation identities separate. Store the exact model, split and dataset provenance in the opt-in project. Never default to a learned model. Do not infer technique labels from overlap length.
3. Compare only compatible preference features. Exclude superseded votes, ties and neither. Report support when no reliable model can be fitted.
4. Apply bounded ranking costs to existing safe automatic candidates, preserving exact manual decisions, timing checks and repairs. Expose requested model, predictions and evaluation in Playlist Studio. Test with HouseMixN3 and synthetic regressions.
