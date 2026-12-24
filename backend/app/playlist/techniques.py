"""Inspectable DJ performances on the V2 phrase clock."""
from bisect import bisect_left

from .planner import digest, validate_automation

VERSION = 'dj-library-1'
LIBRARY = {
    'exchange': ('Phrase exchange', 'Use a gradual entrance and exchange bass on a quiet downbeat.'),
    'progressive': ('Progressive EQ blend', 'Allow at least eight bars for a gradual frequency handoff.'),
    'percussion': ('Percussion layering', 'Use four stems and at least four bars to bring drums in first.'),
    'vocal': ('Vocal to instrumental', 'Use four stems, an outgoing vocal ending and a quiet incoming backing.'),
    'breakdown': ('Breakdown to drop', 'Align a breakdown or build with a detected incoming drop.'),
    'harmonic': ('Harmonic blend', 'Use eight or more bars with matching estimated keys and compatible pitch content.'),
}


def catalog(engine):
    if engine not in ('v2', 'v2-stems'):
        return {}
    return {key: dict(label=label, hint=hint) for key, (label, hint) in LIBRARY.items()
            if engine == 'v2-stems' or key not in ('percussion', 'vocal')}


def validate_choice(engine, edit):
    if 'technique' not in edit:
        return
    if 'preset' in edit or edit['technique'] not in catalog(engine):
        raise ValueError('Choose one supported V2 technique or a stereo preset')


def eligible(c, i, sections, contexts, ending, stems, quiet_backing, keys_match):
    options = {'exchange': 'A quiet downbeat leaves room for the bass exchange.'}
    if c['bars'] >= 8:
        options['progressive'] = 'The overlap has room for a gradual three-band blend.'
        if keys_match and c['scores']['harmony'] < .18:
            options['harmonic'] = 'Estimated keys match and the cue pitch profiles are close.'
    a, b = (s['role'] for s in sections)
    if a in ('breakdown', 'build') and b == 'drop' and i >= 8:
        options['breakdown'] = 'The outgoing '+a+' meets an incoming drop.'
    if stems and c['bars'] >= 4:
        options['percussion'] = 'Isolated drums can enter before the incoming bass and melody.'
        phrases = contexts[0].phrases
        prior = bisect_left(contexts[0].starts, c['a_beats'][i])-1
        if ending is None and prior >= 0 and phrases[prior]['end_supported']:
            ending = phrases[prior]['end']
        if (ending is not None and c['a_cue'] < ending <= c['a_beats'][i-4]
                and quiet_backing()):
            options['vocal'] = 'The outgoing vocal finishes over a quiet instrumental entrance.'
    return options


# Musically required matches are never traded away for variety.
STRONG = ('breakdown', 'vocal')
VARIETY = ('exchange', 'progressive', 'percussion', 'harmonic')


def preferred(c, options):
    a, b = (s['role'] for s in c['phrase']['sections'])
    for key in STRONG:
        if key in options:
            return key
    if 'percussion' in options and (a == 'outro' or b == 'intro'):
        return 'percussion'
    if c['bars'] >= 16:
        return 'harmonic' if 'harmonic' in options else 'progressive'
    return 'exchange'


def choose(c, options, history=()):
    """Best fit for this join, with a set-level penalty for repeating recent techniques."""
    first = preferred(c, options)
    if not history or first in STRONG:
        return first
    ranking = [first, *(k for k in VARIETY if k in options and k != first)]
    def penalty(rank, key):
        recent = list(history[-3:])
        return .12*rank + (.35 if recent[-1] == key else 0.) + .12*recent[:-1].count(key)
    return min(enumerate(ranking), key=lambda item: (penalty(*item), item[0]))[1]


def perform(c, requested, custom=None, history=()):
    """Apply after placement so technique variations never move a winning cue."""
    options = c.pop('technique_options')
    key = requested or choose(c, options, history)
    c['technique'] = dict(version=VERSION, requested=requested or 'auto', applied=key,
                          label=LIBRARY[key][0], reason=options[key], eligible=list(options))
    if not requested and key != preferred(c, options):
        c['technique']['set_variety'] = dict(preferred=preferred(c, options), recent=list(history[-3:]))
        c['technique']['reason'] += ' Chosen for variety after ' + LIBRARY[history[-1]][0].lower() + '.'
    i = c['phrase']['bar']*4
    phase = [t/c['duration'] for t in c['output_beats']]
    left, mid = phase[i-4], phase[i]
    a, b = c['automation']['a'], c['automation']['b']
    if key in ('progressive', 'harmonic'):
        # Keep the outgoing vocal hold intact. Open highs before the lower mids.
        b['gain'] = [[0, 0], [mid*.5, .28], [mid, .70], [1, 1]]
        cut = -3 if key == 'harmonic' else -8
        b['mid'] = [[0, cut], [mid, cut*.4], [1, 0]]
        a['mid'] = [[0, 0], [mid, cut*.35], [1, cut]]
        b['high'] = [[0, -5], [mid*.7, 0], [1, 0]]
        a['high'] = [[0, 0], [mid*.7, -2], [1, -8]]
        if key == 'harmonic':
            b['gain'][1][1] = .36
            b['high'][0][1] = -2
    elif key == 'percussion':
        b['gain'] = [[0, 0], [mid*.5, .36], [mid, .72], [1, 1]]
    elif key == 'vocal':
        a['gain'] = [[0, 1], [left, 1], [mid, .68], [1, 0]]
        b['gain'] = [[0, 0], [left, .38], [mid, .75], [1, 1]]
    elif key == 'breakdown':
        b['gain'] = [[0, 0], [left, .22], [phase[i-1], .57], [mid, .94], [1, 1]]
        a['gain'] = [[0, 1], [left, 1], [mid, .35], [(1+mid)/2, .12], [1, 0]]
        b['lp'] = [[0, 1800], [left, 4800], [mid, 20000], [1, 20000]]
        a['low'] = [[0, 0], [left, 0], [mid, -18], [1, -24]]
        b['low'] = [[0, -18], [phase[i-1], -14], [mid, 0], [1, 0]]
    if custom is not None:
        c['automation'] = custom
        c['phrase']['custom_deck'] = True
    validate_automation(c['automation'])
    c['placement_id'] = c.pop('id')
    c['id'] = digest(c)[:24]


def shape_stems(join, side, curves, before, center, after):
    key = join.get('technique', {}).get('applied')
    incoming = side == 'b'
    if key == 'percussion':
        if incoming:
            curves['drums'] = [[0, 1.22], [before, 1.12], [after, 1], [1, 1]]
            curves['other'] = [[0, 0], [before, .2], [after, .87], [1, 1]]
            curves['bass'] = [[0, 0], [before, .08], [after, 1], [1, 1]]
        else:
            curves['drums'] = [[0, 1], [before, .78], [after, .28], [1, 0]]
    elif key == 'vocal':
        if incoming:
            curves['vocals'] = [[0, 0], [after, 0], [1, 1]]
            curves['other'] = [[0, .8], [center, .93], [1, 1]]
        else:
            curves['other'] = [[0, 1], [before, .58], [after, .12], [1, 0]]
    elif key == 'breakdown':
        curves['bass'] = ([[0, 0], [before, 0], [center, 1], [1, 1]] if incoming else
                          [[0, 1], [before, 1], [center, 0], [1, 0]])
    elif key == 'harmonic':
        curves['other'] = ([[0, .85], [center, 1], [1, 1]] if incoming else
                           [[0, 1], [center, 1], [1, 0]])
    return curves
