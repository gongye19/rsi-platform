"""Fakes for experiment tests that need neither a Git repository nor a business service."""
from types import SimpleNamespace

from rsi_platform.application.experiments.context import ValidationPolicy

from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS

GEPA = OPTIMIZERS["gepa"]


def fake_git():
    delivery = GitDelivery("a" * 40, "b" * 64, "refs/heads/experiments/test/harness/runs/test")
    return SimpleNamespace(local=None, stage=lambda *_args, **_options: delivery, execution_upload=lambda *_args: {})


def trial_settings(run, **values):
    """Settings whose business is the function `run(candidate, public_task, request_id)`."""
    service = SimpleNamespace(run_bundle=lambda candidate, public, request_id, _delivery, _upload:
                              run(candidate, public, request_id))
    defaults = dict(git=fake_git(), service=service, optimizer=GEPA, benchmark_version="v1", business_capabilities=None,
                    inputs=(), trace_events=(), max_parallel_trials=1,
                    validation=ValidationPolicy(repeats=values.pop("validation_repeats", 1),
                        min_correct_delta=values.pop("validation_min_correct_delta", None),
                        trial_score_delta=values.pop("validation_trial_score_delta", None)))
    return SimpleNamespace(**{**defaults, **values})


def phases(ledger):
    return [phase for phase, in ledger.db.execute("SELECT phase FROM trials ORDER BY ordinal")]
