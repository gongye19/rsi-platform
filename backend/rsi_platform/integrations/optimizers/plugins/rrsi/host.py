"""Bind original RRSI to the platform trial and reflection budgets."""

from rsi_platform.integrations.optimizers.host import SearchHost
from rsi_platform.integrations.optimizers.native_projection import NativeProjection
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.validation import positive


class RrsiSearch(SearchHost):
    def __init__(self, config, reflection, launch):
        super().__init__(config, reflection, launch)
        defaults = {"T": 1, "k": 2, "m": 1, "b_min": 1, "b_max": 4, "w": 3,
                    "n_fail_traces": 4, "n_success_traces": 2, "smoke_tasks": 1}
        self.parameters = {key: positive(self.options.pop(key, value), key, integer=True)
                           for key, value in defaults.items()}
        for key, default, upper in (("delta", None, 1), ("beta0", 0.1, None), ("beta1", 40, None),
                                    ("w_s", 100, None), ("w_c", 15, None), ("w_n", 0.5, None)):
            value = self.options.pop(key, default)
            if value is None and key == "delta":
                self.parameters[key] = None
                continue
            if (not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value < float("inf")
                    or (upper is not None and value > upper)):
                raise ValueError(f"Invalid RRSI parameter {key}")
            self.parameters[key] = value
        repairs = self.options.pop("repair_rounds", 1)
        if (self.options or self.parameters["m"] > 8 or self.parameters["b_min"] > self.parameters["b_max"]
                or type(repairs) is not int or repairs < 0):
            raise ValueError("Invalid RRSI options, variant count, or edit budget")
        if self.parameters["delta"] is None and self.parameters["k"] < 2:
            raise ValueError("RRSI needs k >= 2 to calibrate delta, or an explicit delta")
        self.parameters["repair_rounds"] = repairs
        self.exports.update((item["id"], item) for item in self.optimizer.exports if item["required"])

    def trial_budget(self, plan: dict, acceptance_count: int) -> TrialBudget:
        available = self.search_trial_budget(acceptance_count)
        planned = plan["max_train_calls"]
        return TrialBudget(search=planned, retries=available - planned, acceptance=self.config.max_trials - available)

    def plan(self, search_cases, acceptance_count):
        if not isinstance(self.projection, NativeProjection):
            raise ValueError("RRSI requires a native worktree")
        train = self.benchmark_inputs(search_cases)["train"]
        measurement = len(train) * self.parameters["k"]
        smoke = min(len(train), self.parameters["smoke_tasks"])
        # The pinned driver repairs the draft before a single smoke. Auto-calibration
        # bootstraps the completed baseline measurements without rerunning them.
        worst = measurement + self.parameters["T"] * self.parameters["m"] * (measurement + smoke)
        if worst > self.search_trial_budget(acceptance_count):
            raise ValueError(f"RRSI needs a search budget of {worst} trials plus final validation")
        return {"seed_candidate": self.projection.seed, "targets": self.projection.targets,
                "train": train, "max_model_calls": self.config.max_proposals, "max_train_calls": worst,
                "parameters": self.parameters}


STRATEGY = RrsiSearch
