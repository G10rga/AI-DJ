"""Local blind V2 listening sessions. Worker results stay sealed until a verdict."""
import json
import math
from pathlib import Path
import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from scripts.setup_timeline import sha256
from .learning import train
from .planner import digest
from .render import loudness, run_audio
from .store import Projects
from .techniques import LIBRARY

PIPE = 'v2-studio-1'
TAGS = ['Vocal clash', 'Timing', 'Energy loss', 'Abrupt entry', 'Abrupt exit', 'Bass conflict',
        'Double kicks', 'Harmony', 'Stem artifacts', 'Other']


def compare_key(plan):
    j = plan['joins'][0]
    return digest([j['geometry_id'], j['phrase']['bar'], j['automation'], j.get('stems')])


def mix_clip(store, job, owner, project, work, name, stage, *, unverified=False):
    """Render one pair and cut 36 seconds around its bass exchange."""
    from .jobs import Unmixable, execute
    child = dict(job, payload=dict(pipeline=PIPE, action='audition', snapshot=project, unverified=unverified))
    result = execute(store, child, owner, stage)
    if not result.get('mixed'):
        raise Unmixable(result.get('reason') or 'No safe transition')
    plan = result['plan']
    j = plan['joins'][0]
    middle = j['start']+j['output_beats'][j['phrase']['bar']*4]
    if min(middle, plan['duration']-middle) < 18:
        raise Unmixable('Not enough surrounding music for a matched 36-second comparison.')
    raw = work/f'clip-{name}.wav'
    run_audio([store.settings.ffmpeg, '-v','error','-nostdin','-y','-ss',str(middle-18),'-i',
               str(result['mixed']),'-t','36','-c:a','pcm_f32le',str(raw)])
    # Remove only this worker's generated decks, never cached source warps.
    for deck in work.glob('*/deck.wav'):
        deck.unlink()
    return dict(plan=plan, audit=result['audit'], raw=raw)


def finish(clips, work, settings, filters=()):
    """Process every clip identically, match loudness, shuffle and encode as a, b."""
    for clip in clips:
        if filters:
            shaped = clip['raw'].with_name(clip['raw'].stem+'-shaped.wav')
            run_audio([settings.ffmpeg,'-v','error','-nostdin','-y','-i',str(clip['raw']),
                       '-af',','.join(filters),'-c:a','pcm_f32le',str(shaped)])
            clip['raw'].unlink()
            clip['raw'] = shaped
        meters = loudness(clip['raw'], settings)
        clip.update(level=float(meters['input_i']), peak=float(meters['input_tp']))
    target = min([-15.] + [c['level']-c['peak']-2 for c in clips])
    if not math.isfinite(target):
        raise ValueError('Invalid clip loudness')
    secrets.SystemRandom().shuffle(clips)
    for slot, clip in zip('ab', clips):
        output = work/(slot+'.mp3')
        run_audio([settings.ffmpeg,'-v','error','-nostdin','-y','-i',str(clip['raw']),
                   '-af',f"volume={target-clip['level']:.3f}dB",'-b:a','320k',str(output)])
        clip.pop('raw').unlink()
        meters = loudness(output, settings)
        clip.update(audio_hash=sha256(output), lufs=float(meters['input_i']))
        if not math.isfinite(clip['lufs']) or not float(meters['input_tp']) <= -1:
            raise ValueError('Encoded comparison peak check failed')
    if len(clips) == 2 and abs(clips[0]['lufs']-clips[1]['lufs']) > .3:
        raise ValueError('Could not match playback levels')
    for name in ('input.f32','output.f32','mix.f32','mix.wav'):
        (work/name).unlink(missing_ok=True)


def generate(store, job, owner, work, progress):
    payload = job['payload']
    if payload['mode'] == 'measure':
        from .dj_training import execute as measure
        return measure(store, job, owner, work, progress)
    sources = payload['sources']
    settings = store.settings
    for source in sources:
        if sha256(Path(source['path'])) != source['content_hash']:
            raise ValueError('Source changed. Import the original again.')
    if payload['mode'] == 'import':
        if sha256(Path(payload['recording'])) != payload['recording_hash']:
            raise ValueError('Recording changed before import')
        path = work/'manifest.json'
        path.write_text(json.dumps(dict(title=payload['title'], recording=payload['recording'],
            tracks=[dict(title=s['name'], sources=[s['path']]) for s in sources])), encoding='utf8')
        refs = store.reviews.references
        identity = refs.import_manifest(path)['id']
        refs.align(identity, lambda i,n,t: progress('Aligning original songs', .05+.6*i/n))
        batch = store.reviews.extract(identity, lambda i,n,t: progress('Preparing review', .68+.3*i/n))
        return dict(reference_id=identity, draft_id=batch['id'])
    if payload['mode'] == 'benchmark':
        from .benchmark import generate as benchmark
        return benchmark(store, job, owner, work, progress)
    clips = []
    for index in range(2):
        project = dict(sources=sources, revision=1, engine='v2-stems', grids={}, transitions={})
        label = 'Standard V2'
        if index:
            first = clips[0]['plan']['joins'][0]
            if payload.get('ranker'):
                project['ranker'] = payload['ranker']
                label = 'Reference model'
            else:
                options = [k for k in first['technique']['eligible'] if k != first['technique']['applied']]
                if not options:
                    raise ValueError('No distinct technique fits the winning cues. Try another pair.')
                if payload.get('personal'):
                    weights = payload['personal']['weights']
                    key = max(first['technique']['eligible'], key=lambda k: weights.get(k, 0))
                    if key not in options or weights.get(key, 0) <= weights.get(first['technique']['applied'], 0):
                        raise ValueError('Your model has no preferred alternative at these cues.')
                    label = 'Personal model'
                else:
                    key = secrets.choice(options)
                    label = 'Alternate technique'
                project['transitions']['0'] = dict(technique=key, bars=first['bars'],
                                                  a_cue=first['a_cue'], b_cue=first['b_cue'])
        def stage(message, fraction):
            progress('Preparing comparison audio', .02+.43*(index+fraction))
        clip = mix_clip(store, job, owner, project, work, str(index), stage)
        plan = clip['plan']
        j = plan['joins'][0]
        if index:
            if compare_key(plan) == compare_key(clips[0]['plan']):
                raise ValueError('Both versions made the same transition. Try another pair.')
            if not payload.get('ranker') and (first['geometry_id'], first['phrase']['bar']) != (j['geometry_id'], j['phrase']['bar']):
                raise ValueError('The two techniques could not use identical cues.')
        clips.append(dict(clip, label=label))
    progress('Matching playback levels', .93)
    finish(clips, work, settings)
    return dict(clips=clips, source_hashes=[s['content_hash'] for s in sources])


def fit_preferences(rows):
    """Regularized pairwise logistic scores. Never infer winners from neutral judgments."""
    def fit(data):
        weights = dict.fromkeys(LIBRARY, 0.)
        for _ in range(100):
            gradient = {k:-v for k,v in weights.items()}
            for row in data:
                a,b = row['winner'], row['loser']
                error = 1/(1+math.exp(weights[a]-weights[b]))
                gradient[a] += error
                gradient[b] -= error
            for k in weights:
                weights[k] += gradient[k]/(len(data)+1)
        return weights
    groups = {tuple(r['sources']) for r in rows}
    if len(rows)<6 or len(groups)<3:
        raise ValueError('Collect six technique preferences across at least three song pairs.')
    results = []
    for pair in groups:
        train_rows = [r for r in rows if set(pair).isdisjoint(r['sources'])]
        if not train_rows:
            continue
        weights = fit(train_rows)
        results.extend(weights[r['winner']]>weights[r['loser']] for r in rows if tuple(r['sources'])==pair)
    model = dict(version='studio-preferences-1', weights=fit(rows), comparisons=len(rows), pairs=len(groups),
                 examples=rows, held_out=len(results), accuracy=sum(results)/len(results) if results else None,
                 active=False)
    return dict(model,id=digest(model))


class Studio:
    def __init__(self, workflow):
        self.w = workflow
        with workflow.db.connection() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS studio_votes(job TEXT PRIMARY KEY, verdict TEXT NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE IF NOT EXISTS studio_models(id TEXT PRIMARY KEY, model TEXT NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            ''')

    def job(self, identity):
        job = self.w.job(identity, internal=True)
        if job['payload'].get('pipeline') != PIPE:
            raise KeyError(identity)
        return job

    def public(self, identity):
        job = self.job(identity)
        with self.w.db.connection() as c:
            vote = c.execute('SELECT verdict FROM studio_votes WHERE job=?',(identity,)).fetchone()
        out = {k:job[k] for k in ('id','progress','stage','status','error')}
        out.update(names=[s['name'] for s in job['payload']['sources']], mode=job['payload']['mode'])
        if out['mode'] == 'benchmark':
            out.update(blind=bool(job['payload'].get('recording')), unplaced=(job['result'] or {}).get('unplaced'))
        if vote:
            out['vote'] = json.loads(vote[0])
            out['reveal'] = []
            for clip in job['result']['clips']:
                if 'plan' not in clip:
                    out['reveal'].append(dict(label=clip['label'], at=clip['found']['seconds']))
                    continue
                join = clip['plan']['joins'][0]
                out['reveal'].append(dict(label=clip['label'], technique=join['technique']['label'],
                                          bars=join['bars'], entry=join['b_cue'], unverified=clip.get('verified') is False))
        return out

    def media(self, identity, slot):
        job = self.job(identity)
        if slot not in ('a','b') or job['status']!='succeeded' or job['payload']['mode'] in ('import','measure'):
            raise KeyError(identity)
        if 'ab'.index(slot) >= len(job['result']['clips']):
            raise KeyError(identity)
        path = self.w.storage.root/'tmp'/('workflow-'+identity)/(slot+'.mp3')
        if not path.is_file() or sha256(path)!=job['result']['clips']['ab'.index(slot)]['audio_hash']:
            raise ValueError('Comparison audio missing or changed')
        return path

    def vote(self, identity, data):
        job = self.job(identity)
        if data.get('choice') not in ('a','b','good','bad'):
            raise ValueError('Choose A, B, both good or both bad')
        tags = data.get('tags', {})
        if not isinstance(tags,dict) or set(tags)!=set('ab') or any(
                not isinstance(v,list) or len(v)>len(TAGS) or any(t not in TAGS for t in v) for v in tags.values()):
            raise ValueError('Choose valid problem tags')
        if data.get('listened') is not True:
            raise ValueError('Listen to both clips before voting')
        result = job['result']
        if not result or not result.get('clips'):
            raise ValueError('This comparison has no clips to judge')
        if job['payload']['mode'] == 'benchmark' and not result['blind'] and data.get('spotify') is not True:
            raise ValueError('Play this transition in Spotify before choosing')
        for slot, _ in zip('ab', result['clips']):
            self.media(identity, slot)
        verdict = dict(choice=data['choice'], tags=tags, result_hash=digest(result))
        with self.w.db.connection() as c:
            if not c.execute('INSERT OR IGNORE INTO studio_votes(job,verdict) VALUES (?,?)',
                             (identity,json.dumps(verdict))).rowcount:
                raise ValueError('A verdict has already been recorded')
        return self.public(identity)

    def state(self):
        with self.w.db.connection() as c:
            ids = c.execute("SELECT id FROM workflow_jobs WHERE json_extract(payload_json,'$.pipeline')=? ORDER BY rowid DESC",(PIPE,)).fetchall()
            votes = c.execute('SELECT job,verdict FROM studio_votes ORDER BY rowid').fetchall()
            latest = c.execute('SELECT model FROM studio_models ORDER BY rowid DESC LIMIT 1').fetchone()
        counts = dict.fromkeys(['a','b','good','bad'],0)
        examples = []
        for identity, raw in votes:
            vote = json.loads(raw)
            job = self.job(identity)
            if job['payload']['mode'] == 'benchmark':
                continue  # Reported separately and never used for training.
            counts[vote['choice']] += 1
            if vote['choice'] not in ('a','b'):
                continue
            if job['payload']['mode'] != 'techniques':
                continue
            result = job['result']
            if vote['result_hash'] != digest(result):
                raise ValueError('Voted comparison changed')
            a,b = [clip['plan']['joins'][0]['technique']['applied'] for clip in result['clips']]
            if vote['choice']=='b':
                a,b = b,a
            examples.append(dict(job=identity,winner=a,loser=b,sources=result['source_hashes'],result=vote['result_hash']))
        return dict(jobs=[self.public(r[0]) for r in ids], counts=counts, tags=TAGS, examples=examples,
                    model=json.loads(latest[0]) if latest else None, benchmark=self.benchmark(dict(votes)))

    def benchmark(self, votes):
        from .benchmark import summary
        with self.w.db.connection() as c:
            rows = c.execute("""SELECT id,result_json FROM workflow_jobs WHERE status='succeeded'
                AND json_extract(payload_json,'$.pipeline')=? AND json_extract(payload_json,'$.mode')='benchmark'
                ORDER BY rowid""",(PIPE,)).fetchall()
        found = []
        for identity, raw in rows:
            result, verdict = json.loads(raw), votes.get(identity)
            verdict = json.loads(verdict) if verdict else None
            if verdict and verdict['result_hash'] != digest(result):
                raise ValueError('Voted comparison changed')
            found.append((result, verdict))
        return summary(found)

    def enqueue_benchmark(self, ids, recording=None):
        """One comparison per neighbouring pair, in playlist order."""
        if not isinstance(ids, list) or not 2 <= len(ids) <= 21:
            raise ValueError('Choose 2 to 21 songs in the same order as the Spotify playlist')
        sources = Projects(self.w).sources(ids)
        pairs = list(zip(sources, sources[1:]))
        if any(a['content_hash'] == b['content_hash'] for a, b in pairs):
            raise ValueError('Neighbouring songs must be different')
        extra = dict(recording=str(recording), recording_hash=sha256(recording)) if recording else {}
        return [self.w.enqueue('playlist', dict(pipeline=PIPE, mode='benchmark', sources=list(pair), **extra))['id']
                for pair in pairs]

    def enqueue(self, data):
        mode = data.get('mode')
        if mode not in ('techniques','reference','personal'):
            raise ValueError('Choose a comparison mode')
        sources = Projects(self.w).sources(data.get('tracks'))
        if len(sources)!=2 or sources[0]['content_hash']==sources[1]['content_hash']:
            raise ValueError('Choose two different songs')
        payload = dict(pipeline=PIPE, mode=mode, sources=sources)
        if mode=='reference':
            payload['ranker'] = train(self.w, data.get('model'))
        if mode=='personal':
            model = self.state()['model']
            if not model or model['id']!=data.get('model') or model['id']!=digest({k:v for k,v in model.items() if k!='id'}):
                raise ValueError('Train or refresh your preference model first')
            payload['personal'] = model
        return self.w.enqueue('playlist', payload)['id']

    def measure(self, draft_id):
        from .dj_training import snapshot
        if not isinstance(draft_id, str):
            raise ValueError('Choose a reference set')
        return self.w.enqueue('playlist', dict(pipeline=PIPE, mode='measure', sources=[], draft_id=draft_id,
                                               snapshot=snapshot(self.w, draft_id)))['id']

    def fit(self):
        model = fit_preferences(self.state()['examples'])
        with self.w.db.connection() as c:
            c.execute('INSERT OR IGNORE INTO studio_models(id,model) VALUES (?,?)',(model['id'],json.dumps(model)))
        return model


def router(workflow):
    routes = APIRouter(prefix='/api/v1/studio')
    studio = Studio(workflow)

    async def call(fn, *args):
        try:
            return await run_in_threadpool(fn, *args)
        except KeyError:
            raise HTTPException(404, 'Studio session not found')
        except (ValueError, TypeError, OSError) as exc:
            raise HTTPException(422, str(exc))

    @routes.get('')
    async def state():
        return await call(studio.state)

    @routes.post('/generate')
    async def start(data: dict):
        return dict(id=await call(studio.enqueue, data))

    @routes.post('/measure')
    async def measure(data: dict):
        return dict(id=await call(studio.measure, data.get('draft_id')))

    @routes.get('/measurements')
    async def measurements(draft_id: str):
        from .dj_training import summary
        return await call(summary, workflow, draft_id)

    @routes.post('/train')
    async def fit():
        return await call(studio.fit)

    async def receive(request):
        """Stream an upload into owner storage. Returns None for an empty body."""
        size, file = 0, workflow.storage.new_upload_path()
        try:
            with file.open('wb') as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size>workflow.settings.max_upload_bytes:
                        raise HTTPException(413,'Recording exceeds the upload limit')
                    workflow.storage.require_space(len(chunk),workflow.settings.min_free_bytes)
                    stream.write(chunk)
        except BaseException:
            file.unlink(missing_ok=True)
            raise
        if not size:
            file.unlink()
            return None
        return file

    @routes.post('/benchmark')
    async def benchmark(request: Request):
        try:
            ids = json.loads(request.headers.get('x-sources','[]'))
        except ValueError:
            raise HTTPException(422, 'Choose songs in playlist order')
        file = await receive(request)
        try:
            return dict(ids=await call(studio.enqueue_benchmark, ids, file))
        except HTTPException:
            if file is not None:
                file.unlink(missing_ok=True)
            raise

    @routes.post('/import')
    async def importing(request: Request):
        try:
            ids = json.loads(request.headers.get('x-sources','[]'))
            if not isinstance(ids,list) or not 2<=len(ids)<=200 or not all(isinstance(i,str) for i in ids):
                raise ValueError('Select ordered originals')
            catalog = {s['id']:s for s in await call(workflow.catalog, True)}
            sources = [catalog[i] for i in ids]
        except (ValueError, KeyError):
            raise HTTPException(422, 'Choose 2 to 200 originals in recording order')
        from urllib.parse import unquote
        title = unquote(request.headers.get('x-title','DJ recording'))[:160]
        file = await receive(request)
        if file is None:
            raise HTTPException(422,'Choose a recording')
        try:
            job = await call(workflow.enqueue, 'playlist', dict(pipeline=PIPE, mode='import',
                             recording=str(file), title=title, sources=sources, recording_hash=await call(sha256,file)))
            file = None
            return dict(id=job['id'])
        finally:
            if file is not None:
                file.unlink(missing_ok=True)

    @routes.get('/{identity}/audio/{slot}')
    async def audio(identity: str, slot: str):
        return FileResponse(await call(studio.media,identity,slot), media_type='audio/mpeg',
                            headers={'Cache-Control':'private, no-store'})

    @routes.post('/{identity}/vote')
    async def vote(identity: str, data: dict):
        return await call(studio.vote, identity, data)

    @routes.post('/{identity}/{action}')
    async def control(identity: str, action: str):
        await call(studio.job, identity)
        if action not in ('retry','cancel'):
            raise HTTPException(404)
        job = await call(workflow.retry if action=='retry' else workflow.cancel, identity)
        return dict(id=job['id'])

    return routes
