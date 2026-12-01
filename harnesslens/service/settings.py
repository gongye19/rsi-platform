"""Server-owned configuration choices and immutable per-task profile snapshots."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import tomllib

from .config import load_profile, profile_environment
from harnesslens.core.model_config import APIS, clean_base_url
from harnesslens.harnesses.component_policy import EXPERIMENTAL_FIELDS
from harnesslens.harnesses.opencode_components import COMPONENTS, PROPOSAL_ONLY

# Bounds mirror the corresponding runtime settings. No invented optimizer knobs.
PARAMETERS = {
    'HAI_TOTAL_CREATION_BUDGET': ('Creation budget', 200, 1, 10000),
    'HAI_TRAIN_ROLLOUT_REPEATS': ('TRAIN repeats per task', 2, 1, 2),
    'HAI_TEST_ROLLOUT_REPEATS': ('TEST repeats per task', 2, 1, 2),
    'HAI_MAX_ROLLOUT_CONCURRENCY': ('Task concurrency', 4, 1, 64),
    'HAI_MAX_ANALYSIS_CONCURRENCY': ('Analysis concurrency', 2, 1, 64),
    'HAI_PROVIDER_MAX_CONCURRENCY': ('Model request concurrency', 4, 1, 64),
    'HAI_CRM_TIMEOUT_S': ('Native execution timeout (s)', 900, 30, 7200),
    'HAI_INTELLIGENT_TIMEOUT_S': ('Analysis timeout (s)', 1200, 30, 7200),
    'HAI_PROVIDER_HTTP_TIMEOUT_S': ('Model request timeout (s)', 180, 1, 7200),
    'HAI_PROVIDER_REQUEST_BUDGET_S': ('Request retry deadline (s)', 420, 1, 7200),
    'HAI_PROVIDER_RETRY_ATTEMPTS': ('Maximum request attempts', 4, 1, 6),
    'HAI_INTELLIGENT_CONTEXT_LIMIT': ('Analysis context limit (tokens)', 200000, 4096, 1050000),
    'HAI_EXECUTION_MAX_OUTPUT_TOKENS': ('Execution output limit (0 = default)', 0, 0, 1000000),
    'HAI_ANALYSIS_MAX_OUTPUT_TOKENS': ('Analysis output limit (0 = default)', 0, 0, 1000000),
    'HAI_JUDGE_MAX_OUTPUT_TOKENS': ('Judge output limit (0 = default)', 0, 0, 1000000),
}
_cache = {}
_lock = threading.Lock()


def _register(result, row, provider, env, models=()):
    base = row.get('base_url') or env.get(row.get('base_url_env'), '')
    if not base:
        return
    try:
        base = clean_base_url(base.strip())
    except ValueError:
        return
    identity = hashlib.sha256(json.dumps([provider, base, row['api'], row['api_key_env']]).encode()).hexdigest()[:16]
    entry = result.setdefault(identity, {'id': identity, 'config': row, 'base': base,
        'key': env.get(row['api_key_env'], '').strip(), 'models': set(), 'provider': provider})
    entry['models'].update(models)


def _register_private_connections(result, env):
    for name in sorted(env):
        match = re.fullmatch(r'HAI_PROVIDER_([A-Z0-9]+(?:_[A-Z0-9]+)*)_BASE_URL', name)
        if not match:
            continue
        provider = match[1].lower()
        prefix = f'HAI_PROVIDER_{match[1]}'
        api = env.get(prefix + '_API', 'chat_completions').strip()
        if api not in APIS:
            continue
        row = {'api': api, 'api_key_env': prefix + '_API_KEY', 'base_url_env': name}
        models = (model.strip() for model in env.get(prefix + '_MODELS', '').split(','))
        _register(result, row, provider, env, (f'{provider}/{m}' for m in models if _valid_model_name(m)))


def connections(profiles, *, active_env=None):
    result = {}
    if active_env is not None:
        _register_private_connections(result, active_env)
    for path in sorted(Path(profiles).glob('*.toml')):
        try:
            profile = load_profile(path)
            env = profile_environment(profile)
        except (OSError, ValueError):
            continue
        if active_env is None:
            _register_private_connections(result, env)
        for row in profile.get('models', {}).values():
            if row.get('managed_by'):
                continue
            refs = [row[field] for field in ('api_key_env', 'base_url_env') if field in row]
            if active_env is not None and any(active_env.get(ref) != env.get(ref) for ref in refs):
                continue
            config = {key: row[key] for key in ('api', 'api_key_env', 'base_url', 'base_url_env') if key in row}
            _register(result, config, row['model'].split('/', 1)[0], env, (row['model'],))
    return result


def benchmark_choices():
    from .library import benchmark_entries
    return [{'id': row['id'], 'label': row['label']} for row in benchmark_entries()]


def selected_benchmark(value):
    from harnesslens.benchmarks.cell_config import _ALIASES
    if not isinstance(value,str) or not value.strip():
        raise ValueError('Select a benchmark')
    value=value.strip()
    from .library import benchmark_entries
    match=next((row for row in benchmark_entries() if row['id']==value),None)
    if match: value=match['source']
    if value.lower() in _ALIASES:
        return value.lower()
    path=Path(value).expanduser().resolve()
    if path.suffix != '.toml' or not path.is_file():
        raise ValueError('Custom benchmark must be an existing TOML descriptor')
    from harnesslens.benchmarks.jsonl_adapter import JsonlAdapter
    from .config import ROOT
    adapter=JsonlAdapter(ROOT,path)
    adapter._tasks()  # Validate tasks and split without running the scorer.
    return str(path)


def _valid_model_name(name):
    return isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_./:-]{1,159}', name)


def _model_names(item, *, discover=True):
    models = set(item['models'])
    if not discover or not item['key']:
        return models
    cache_key = (item['id'], hashlib.sha256(item['key'].encode()).hexdigest())
    with _lock:
        cached = _cache.get(cache_key)
    if not cached or time.monotonic() >= cached[0]:
        import httpx
        found = set()
        ttl = 30
        try:
            response = httpx.get(item['base'] + '/models', headers={'Authorization': 'Bearer ' + item['key']}, timeout=3)
            response.raise_for_status()
            data = response.json()
            rows = data.get('data', data.get('models', [])) if isinstance(data, dict) else []
            for row in rows if isinstance(rows, list) else []:
                model = (row.get('id') or row.get('slug')) if isinstance(row, dict) else row
                if _valid_model_name(model):
                    found.add(item['provider'] + '/' + model)
            ttl = 600
        except (ValueError, OSError, httpx.HTTPError):
            pass
        cached = (time.monotonic() + ttl, found)
        with _lock:
            _cache[cache_key] = cached
    return models | cached[1]


def _model_choices(available, *, discover=True):
    if not available:
        return []
    items = list(available.values())
    with ThreadPoolExecutor(max_workers=min(6, len(items))) as executor:
        names = list(executor.map(lambda item: _model_names(item, discover=discover), items))
    choices = []
    label_counts = {}
    for item, models in zip(items, names):
        for model in models:
            name = model.split('/', 1)[1]
            label_counts[name] = label_counts.get(name, 0) + 1
            choices.append({'id': item['id'] + ':' + model, 'model': model, 'name': name,
                            'provider': item['provider'], 'connection_id': item['id'],
                            'api': item['config']['api'], 'configured': bool(item['key'])})
    for row in choices:
        row['label'] = row['name'] if label_counts[row['name']] == 1 else row['name'] + ' · ' + row['provider']
    return sorted(choices, key=lambda row: (row['label'].casefold(), row['id']))


def catalog(profiles, *, discover=True):
    choices = _model_choices(connections(profiles), discover=discover)
    from .library import harness_entries
    return {'models': choices, 'benchmarks': benchmark_choices(), 'harnesses': harness_entries(), 'components': [{'id': key, 'name': value} for key, value in COMPONENTS],
            'proposal_only': sorted(PROPOSAL_ONLY), 'experimental_fields': sorted(EXPERIMENTAL_FIELDS),
            'parameters': [{'key': k, 'label': v[0], 'default': v[1], 'min': v[2], 'max': v[3]} for k, v in PARAMETERS.items()]}


def profile_preview(path, profiles):
    profile = load_profile(path)
    env = profile_environment(profile)
    available = connections(profiles, active_env=env)
    selected = {'execution': 'business_agent' if profile['agent_config'] else '', 'analysis': ''}
    for role, row in profile.get('models', {}).items():
        if row.get('managed_by'):
            selected[role] = 'business_agent'
            continue
        source = row.get('base_url') or env.get(row.get('base_url_env'), '')
        if not source:
            continue
        base = clean_base_url(source.strip())
        match = next((c for c in available.values() if row['model'] in c['models']
                      and c['base'] == base and c['config']['api'] == row['api']
                      and c['config']['api_key_env'] == row['api_key_env']), None)
        selected[role] = match['id'] + ':' + row['model'] if match else ''
    from harnesslens.benchmarks.cell_config import _ALIASES
    normalized = _ALIASES.get(profile['benchmark'].lower())
    from .library import benchmark_entries, harness_entries
    benchmark_selection = next((row['id'] for row in benchmark_entries() if row['source']==profile['benchmark'] or normalized and _ALIASES.get(row['source'])==normalized),profile['benchmark'])
    harness_selection = next((row['id'] for row in harness_entries() if row['path']==profile['initial_harness']), '')
    return {'name': Path(path).name, 'benchmark': profile['benchmark'], 'benchmark_selection': benchmark_selection, 'mode': profile['mode'],
            'readiness': profile.get('readiness', 'ready'), 'model_options': _model_choices(available),
            'models': {role: {k: row[k] for k in ('model', 'api', 'managed_by') if k in row}
                       for role, row in profile.get('models', {}).items()},
            'dataset': profile.get('dataset',{'domain':'all','train_count':0,'test_count':0}),
            'dataset_selection': profile.get('dataset_selection'),
            'initial_harness_selection': harness_selection, 'model_selection': selected, 'components': profile['components'], 'initial_harness': profile['initial_harness'],
            'business_agent': bool(profile['agent_config']), 'full_evaluation': profile.get('full_evaluation', True),
            'parameters': {k: int(env.get(k, v[1])) for k, v in PARAMETERS.items()}}


def dump_toml(data):
    lines = []
    def value(v):
        if isinstance(v, str): return json.dumps(v, ensure_ascii=False)
        if isinstance(v, bool): return 'true' if v else 'false'
        if type(v) in {int, float}: return str(v)
        if isinstance(v, list): return '[' + ', '.join(value(x) for x in v) + ']'
        raise ValueError('Unsupported profile value')
    def table(items, prefix=''):
        if prefix: lines.append('[' + prefix + ']')
        for key, val in items.items():
            if not isinstance(val, dict): lines.append(key + ' = ' + value(val))
        lines.append('')
        for key, val in items.items():
            if isinstance(val, dict): table(val, prefix + '.' + key if prefix else key)
    table(data)
    return '\n'.join(lines)


def snapshot_profile(source, settings, directory, profiles):
    if not isinstance(settings, dict) or set(settings) - {'models', 'components', 'parameters', 'initial_harness', 'full_evaluation', 'benchmark', 'dataset'}:
        raise ValueError('Unknown task settings')
    loaded = load_profile(source)
    raw = tomllib.loads(Path(source).read_text())
    for key in ('benchmark', 'initial_harness', 'baseline_event', 'agent_config', 'env_file', 'submission'):
        raw[key] = loaded[key]
    if 'benchmark' in settings:
        raw['benchmark'] = selected_benchmark(settings['benchmark'])
    if 'models' in settings:
        selected = settings['models']
        if not isinstance(selected, dict) or set(selected) != {'execution', 'analysis'}:
            raise ValueError('Select execution and analysis models')
        env = profile_environment(loaded)
        available = connections(profiles, active_env=env)
        raw['models'] = {}
        for role, identity in selected.items():
            if identity == 'business_agent' and role == 'execution' and loaded['agent_config']:
                raw['models'][role] = {'managed_by': 'business_agent'}
                continue
            if not isinstance(identity, str) or ':' not in identity:
                raise ValueError('Unknown model choice')
            connection_id, model = identity.split(':', 1)
            if connection_id not in available:
                raise ValueError('Unknown model connection')
            conn = available[connection_id]
            if not conn['key']:
                raise ValueError('Selected model credential is unavailable in this task environment')
            if model not in _model_names(conn):
                raise ValueError('Selected model is unavailable from this connection')
            raw['models'][role] = {**{k: v for k, v in conn['config'].items() if k != 'base_url_env'}, 'base_url': conn['base'], 'model': model}
    if 'components' in settings:
        from harnesslens.harnesses.component_policy import normalize_policy
        raw['components'] = normalize_policy(settings['components'])
    parameters = settings.get('parameters', {})
    if not isinstance(parameters, dict) or set(parameters) - set(PARAMETERS):
        raise ValueError('Unknown evolution parameters')
    for key, number in parameters.items():
        _, _, minimum, maximum = PARAMETERS[key]
        if type(number) is not int or not minimum <= number <= maximum:
            raise ValueError(f'{key} must be an integer between {minimum} and {maximum}')
    raw.setdefault('environment', {}).update(parameters)
    # The generic rollout cap must also bound the CRM adapter's own cap.
    if 'HAI_MAX_ROLLOUT_CONCURRENCY' in parameters:
        raw['environment']['HAI_CRM_MAX_CONCURRENCY'] = parameters['HAI_MAX_ROLLOUT_CONCURRENCY']
        raw['environment']['HAI_FDABENCH_MAX_CONCURRENCY'] = parameters['HAI_MAX_ROLLOUT_CONCURRENCY']
    if 'HAI_CRM_TIMEOUT_S' in parameters:
        raw['environment']['HAI_FDABENCH_TIMEOUT_S'] = parameters['HAI_CRM_TIMEOUT_S']
    if 'initial_harness' in settings:
        if not isinstance(settings['initial_harness'], str): raise ValueError('initial_harness must be a path')
        from .library import selected_harness
        raw['initial_harness'] = selected_harness(settings['initial_harness'])
    if 'full_evaluation' in settings:
        if type(settings['full_evaluation']) is not bool: raise ValueError('full_evaluation must be boolean')
        raw['full_evaluation'] = settings['full_evaluation']
    if 'dataset' in settings or 'dataset' in raw:
        from harnesslens.benchmarks.selection import normalize_dataset, resolve_dataset
        incoming=settings.get('dataset',raw.get('dataset',{}))
        if 'dataset' in settings and (not isinstance(incoming,dict) or 'frozen' in incoming):
            raise ValueError('Choose dataset counts and domain; task IDs are generated by the server')
        choice=normalize_dataset(incoming)
        frozen=resolve_dataset(raw['benchmark'],choice,mode=raw.get('mode','train'),full_evaluation=raw.get('full_evaluation',False))
        raw['dataset']={**choice,'frozen':frozen}
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    path = directory / 'profile.toml'
    try:
        path.write_text(dump_toml(raw))
        path.chmod(0o600)
        profile = load_profile(path)
        # Validate complete settings before preserving the draft. This never calls a model.
        if profile.get('readiness', 'ready') == 'ready':
            from .config import invocation
            invocation(profile, 'configuration-check')
    except BaseException:
        path.unlink(missing_ok=True)
        directory.rmdir()
        raise
    return path
