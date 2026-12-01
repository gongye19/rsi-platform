"""Generic TRAIN → frozen TEST orchestration, shared by UI and queue jobs."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sys
from .config import ROOT, invocation, load_profile, run_id
from harnesslens.core.artifacts import write_json


def run(profile_path, identity):
    # The same bounded process/stop handling as the existing local launcher.
    from scripts.run_crm_experiment import execute
    run_id(identity + "-test")
    profile = load_profile(profile_path)
    # Preserve the same frozen TRAIN/TEST selection across all three subprocesses.
    if profile.get('dataset_selection'):
        from harnesslens.benchmarks.selection import resolve_dataset
        resolve_dataset(profile['benchmark'], {**profile['dataset'], 'frozen': profile['dataset_selection']},
                        mode='train', full_evaluation=True)
    training, env = invocation({**profile, 'full_evaluation': False}, identity)
    repeats = str(env.get('HAI_TEST_ROLLOUT_REPEATS', '2'))
    if repeats not in {'1', '2'}: raise ValueError('TEST repeats must be 1 or 2')
    directory = ROOT / 'runs/local_experiments' / identity
    directory.mkdir(parents=True, exist_ok=True)
    configuration_path = directory / 'configuration.json'
    configuration = {'profile': profile['profile_path'], 'fingerprint': profile['fingerprint'],
                     'run_id': identity, 'models': json.loads(env['HAI_MODEL_CONNECTIONS'])}
    existing = configuration_path.is_file()
    if existing and json.loads(configuration_path.read_text()) != configuration:
        raise ValueError('Experiment configuration changed; create a new run')
    if not existing:
        write_json(configuration_path, configuration)
    train_root = ROOT / 'runs/train' / identity
    final_path = train_root / 'submission/final.json'
    stages_path = directory / 'completed_stages.json'
    stages = json.loads(stages_path.read_text()) if stages_path.is_file() else {}
    status_path = directory / 'stage.json'
    if existing and status_path.is_file():
        # A later stage could only start after the preceding command succeeded.
        # This also covers pre-receipt runs and a crash between two receipt writes.
        status = json.loads(status_path.read_text())
        order = ('train', 'test_initial', 'test_selected')
        if status.get('stage') in order:
            index = order.index(status['stage'])
            completed = order[:index + int(status.get('status') == 'succeeded')]
            for stage in completed:
                if stage not in stages:
                    stages[stage] = sha256(final_path.read_bytes()).hexdigest() if stage == 'train' else True
    if 'train' in stages:
        if not final_path.is_file() or sha256(final_path.read_bytes()).hexdigest() != stages['train']:
            raise ValueError('Completed TRAIN submission changed; refusing to rerun or replace it')
    else:
        execute(training, env, 'train', directory)
        stages['train'] = sha256(final_path.read_bytes()).hexdigest()
    write_json(stages_path, stages)
    final = json.loads(final_path.read_text())
    selected = final['selected_version']
    result = {'train_submission': str(final_path), 'selected_version': selected,
              'selected_equals_initial': selected == 'v0'}
    if selected == 'v0':
        write_json(directory / 'result.json', {**result, 'test_status': 'skipped_unchanged'})
        return
    from harnesslens.harnesses.initial_harness import freeze_initial_harness
    from harnesslens.harnesses.opencode_package import export_package
    from harnesslens.benchmarks.cell_config import benchmark_config
    cell = benchmark_config(ROOT, profile['benchmark']).cell
    frozen = freeze_initial_harness(run_root=train_root, cell=cell)
    package = export_package(directory=directory, version='v0', workspace=frozen['workspace'], manifest=frozen['manifest'])
    test_id = identity + '-test'
    common = ['--run-id', test_id, '--benchmark', profile['benchmark'], '--harness', 'opencode', '--repeats', repeats]
    if profile['agent_config']: common += ['--agent-config', profile['agent_config']]
    for stage, command in (
        ('test_initial', ['run_test_baseline.py', *common, '--initial-harness', package['path']]),
        ('test_selected', ['run_test_candidate.py', *common, '--patch-json', str(final_path)]),
    ):
        if stage not in stages:
            execute([sys.executable, *command], env, stage, directory)
            stages[stage] = True
            write_json(stages_path, stages)
    write_json(directory / 'result.json', {**result, 'test_run_id': test_id, 'test_repeats': int(repeats)})


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--run-id', required=True)
    args = parser.parse_args()
    def stop(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    run(args.profile, args.run_id)


if __name__ == '__main__': main()
