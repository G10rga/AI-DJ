"""Queue frozen playlist cases and record explicit, plan-specific listening results."""
import argparse
import json
from pathlib import Path

from backend.app.config import PROJECT_ROOT, Settings
from backend.app.playlist.planner import VERSION, WEIGHT_VERSION, WEIGHTS
from backend.app.playlist.store import Projects
from backend.app.workflow import Workflow
from scripts.setup_timeline import sha256

MANIFEST = PROJECT_ROOT / 'docs/playlist-benchmark.json'


def load_cases():
    data = json.loads(MANIFEST.read_text(encoding='utf-8'))
    groups = {'development': data['development_pairs'], 'evaluation': data['held_out_pairs'],
              'set': [data['five_song_integration']]}
    cases = {f'{group}-{index:02d}': entries
             for group, sets in groups.items() for index, entries in enumerate(sets, 1)}
    return data, cases


def find_sources(workflow, sources):
    catalog = {}
    for entry in workflow.catalog(internal=True):
        if Path(entry['path']).is_file():
            catalog.setdefault(entry['content_hash'], []).append(entry)
    missing = [source['name'] for source in sources if source['content_hash'] not in catalog]
    if missing:
        return None, missing
    return [catalog[source['content_hash']] for source in sources], []


def enqueue(workflow, case, data, sources):
    if (data['planner_version'], data['weights_version'], data['weights']) != (VERSION, WEIGHT_VERSION, WEIGHTS):
        raise ValueError('The benchmark manifest and current planner or weights differ')
    matches, missing = find_sources(workflow, sources)
    if missing:
        raise ValueError('Missing source audio: ' + ', '.join(missing))
    track_ids = []
    for source, entries in zip(sources, matches):
        match = next((entry for entry in entries if sha256(Path(entry['path'])) == source['content_hash']), None)
        if match is None:
            raise ValueError('Registered audio changed: ' + source['name'])
        track_ids.append(match['id'])
    projects = Projects(workflow)
    project = projects.create(track_ids, f'Playlist benchmark {case}')
    action = 'auto' if case.startswith('set-') else 'preview'
    job = projects.enqueue(project['id'], project['revision'], action)
    return {'project_id': project['id'], 'job_id': job['id'], 'case': case,
            'status': job['status'], 'manifest_sha256': sha256(MANIFEST)}


def record(workflow, job_id, case, sources, usability, notes, directory):
    job = workflow.job(job_id, internal=True)
    payload, result = job['payload'], job['result'] or {}
    plan = result.get('plan') or {}
    if [s['content_hash'] for s in payload.get('sources', [])] != [s['content_hash'] for s in sources]:
        raise ValueError('The job sources do not match the frozen case')
    if payload.get('project_revision') != 1 or result.get('project_revision') != 1:
        raise ValueError('Record the original automatic revision to judge usability without edits')
    if not result.get('previews') or not plan.get('id') or payload.get('action') not in ('auto', 'preview'):
        raise ValueError('The job has no playable automatic audition')
    if case.startswith('evaluation-') and (plan['version'], plan['weights_version'], plan['weights']) != (
            VERSION, WEIGHT_VERSION, WEIGHTS):
        raise ValueError('This evaluation audition was rendered with a different planner or weights')
    if not notes.strip():
        raise ValueError('Include the listener’s observation')
    validation = plan.get('validation', {}).get('status')
    project_id = payload['project_id']
    projects = Projects(workflow)
    assets = []
    for preview in result['previews']:
        for track in preview['tracks']:
            path = projects.media(project_id, job_id, track['name'])
            assets.append({'name': track['name'], 'sha256': sha256(path)})
    report = {'case': case, 'job_id': job_id, 'project_id': project_id,
              'plan_id': plan['id'], 'manifest_sha256': sha256(MANIFEST),
              'planner_version': plan['version'], 'weights_version': plan['weights_version'],
              'validation': validation, 'release_eligible': validation == 'aligned', 'audition': assets,
              'owner_judgment': {'usability': usability, 'notes': notes}}
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f'{case}-{job_id}.json').open('x', encoding='utf-8') as file:
        json.dump(report, file, indent=2, ensure_ascii=False)
    return report


def listening_status(directory, cases):
    manifest_hash = sha256(MANIFEST)
    reports = {}
    for path in sorted(directory.glob('*.json')):
        entry = json.loads(path.read_text(encoding='utf-8'))
        case = entry['case']
        if case in cases and entry['manifest_sha256'] == manifest_hash:
            reports.setdefault(case, []).append(entry)
    evaluation = [case for case in cases if case.startswith('evaluation-')]
    ambiguous = [case for case, entries in reports.items() if len(entries) > 1]
    usable = [case for case in evaluation if len(reports.get(case, [])) == 1
              and reports[case][0]['release_eligible']
              and reports[case][0]['owner_judgment']['usability'] == 'usable']
    return {'evaluation_target': 16, 'evaluation_size': len(evaluation),
            'usable': usable, 'multiple_judgments': ambiguous,
            'pending': [case for case in cases if case not in reports]}


def main():
    data, cases = load_cases()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('inventory')
    commands.add_parser('status')
    queue = commands.add_parser('queue')
    queue.add_argument('case', choices=cases)
    judge = commands.add_parser('record')
    judge.add_argument('case', choices=cases)
    judge.add_argument('job_id')
    judge.add_argument('usability', choices=('usable', 'needs-cue-edit', 'unusable'))
    judge.add_argument('--notes', required=True)
    settings = Settings.from_env()
    args = parser.parse_args()
    directory = settings.data_root / 'validation/playlist-listening'
    if args.command == 'status':
        print(json.dumps(listening_status(directory, cases), indent=2))
        return
    workflow = Workflow(settings)
    if args.command == 'inventory':
        rows = {}
        for case, sources in cases.items():
            matches, missing = find_sources(workflow, sources)
            rows[case] = {'available': matches is not None, 'missing': missing}
        report = rows
    elif args.command == 'queue':
        report = enqueue(workflow, args.case, data, cases[args.case])
    else:
        report = record(workflow, args.job_id, args.case, cases[args.case], args.usability, args.notes, directory)
    print(json.dumps(report, indent=2, ensure_ascii=True))


if __name__ == '__main__':
    main()
