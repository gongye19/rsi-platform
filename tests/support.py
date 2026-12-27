"""Fakes for experiment tests that need neither a Git repository nor a business service."""
from types import SimpleNamespace

from rsi_platform.application.experiments.context import ValidationPolicy

from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS

GEPA = OPTIMIZERS["gepa"]


def trial_settings(run, **values):
    """Settings whose business is the function `run(candidate, public_task, request_id)`."""
    service = SimpleNamespace(run_bundle=lambda candidate, public, request_id, _upload, *, version_id=None:
                              run(candidate, public, request_id))
    defaults = dict(git=SimpleNamespace(save=lambda *a, **kw: None, execution_upload=lambda c: {}), service=service, optimizer=GEPA, benchmark_version="v1", business_capabilities=None,
                    inputs=(), trace_events=(), max_parallel_trials=1,
                    validation=ValidationPolicy(repeats=values.pop("validation_repeats", 1),
                        min_correct_delta=values.pop("validation_min_correct_delta", None),
                        trial_score_delta=values.pop("validation_trial_score_delta", None)))
    return SimpleNamespace(**{**defaults, **values})


def phases(ledger):
    return [phase for phase, in ledger.db.execute("SELECT phase FROM trials ORDER BY ordinal")]
