#!/usr/bin/env python3
"""Offline checklist for unknown business interfaces; never call a service/model."""
import argparse
import json
from pathlib import Path
import sys
import tomllib
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harnesslens.harnesses.business_agent import load_config


def inspect(adapter_path, deployment_path):
    adapter = tomllib.loads(Path(adapter_path).read_text())
    deployment = tomllib.loads(Path(deployment_path).read_text())
    agent = adapter.get('agent', {})
    missing = []
    fields = ('url', 'revision', 'answer_path', 'harness_receipt_path') if agent.get('type') == 'http' else ('function', 'revision', 'answer_path', 'harness_receipt_path')
    for field in fields:
        if not agent.get(field): missing.append('agent.' + field)
    if agent.get('type') == 'http' and urlsplit(agent.get('url', '')).hostname not in {'localhost', '127.0.0.1', '::1'}:
        if not agent.get('token_env') and not agent.get('headers_env'):
            missing.append('agent.token_env or headers_env')
    if not adapter.get('capabilities', {}).get('channels'): missing.append('capabilities.channels')
    if not adapter.get('trace'):
        for field in ('usage_path', 'trace_path', 'api_calls_path', 'runtime_report_path'):
            if not agent.get(field): missing.append('agent.' + field)
    for section, fields in {
        'serve': ('url', 'directory', 'provider', 'model'),
        'isolation': ('provisioner', 'acceptance_record'),
        'tool_environment': ('tools_description', 'data_revision', 'dataset_fingerprint', 'acceptance_record'),
        'recovery': ('lookup_by_request', 'cancel_request', 'acceptance_record'),
    }.items():
        for field in fields:
            if not deployment.get(section, {}).get(field): missing.append(section + '.' + field)
    if deployment.get('tool_environment', {}).get('benchmark') == 'fdabench' and not deployment['tool_environment'].get('remote_fda_adapter'):
        missing.append('tool_environment.remote_fda_adapter')
    if urlsplit(deployment.get('serve', {}).get('url', '')).hostname not in {'localhost', '127.0.0.1', '::1'} and not deployment.get('serve', {}).get('password_env'):
        missing.append('serve.password_env')
    if deployment.get('serve', {}).get('version') != '1.18.32': missing.append('serve.version (must be 1.18.32)')
    errors = []
    if agent.get('readiness') != 'ready': errors.append('Adapter remains draft')
    else:
        try: load_config(adapter_path)
        except (ValueError, OSError) as exc: errors.append(str(exc))
    return {'configuration_complete': not missing and not errors, 'missing': missing, 'errors': errors,
            'executed': False, 'business_service_verified': False,
            'note': 'Inventory only; filled strings are not evidence of working tools, sandboxing, cancellation or remote FDA support.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adapter', type=Path, required=True)
    parser.add_argument('--deployment', type=Path, required=True)
    args = parser.parse_args()
    result = inspect(args.adapter, args.deployment)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['configuration_complete'] else 2


if __name__ == '__main__': raise SystemExit(main())
