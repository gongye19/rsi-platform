"""Prepare the data and budget for an original optimizer run."""

from rsi_platform.integrations.optimizers.host import AuthorSearch, SearchConfig
from rsi_platform.protocols.validation import positive


class SkillSearch(AuthorSearch):
    def __init__(self, config: SearchConfig, reflection, launch):
        super().__init__(config, reflection, launch)
        if not config.trace_events:
            raise ValueError("A trace_events selection is required for author Skill optimizers")
        if self.optimizer.name == "skilladam" and not next(iter(self.projection.seed.values())).strip():
            raise ValueError("The seeded SkillAdam mode requires a nonempty Skill body")
        seed = self.options.pop("seed", 42)
        batch = self.options.pop("batch_size", None)
        if batch is not None:
            positive(batch, "batch_size", integer=True)
        key = "num_epochs" if config.optimizer.name == "skillopt" else "iterations"
        rounds = positive(self.options.pop(key, 1), key, integer=True)
        if type(seed) is not int or self.options:
            raise ValueError(f"{config.optimizer.name} supports seed, batch_size and {key}")
        self.parameters = {"seed": seed, "batch_size": batch, key: rounds}

    def plan(self, search_cases, validation_count):
        inputs = self.benchmark_inputs(search_cases)
        train, val = inputs["train"], inputs["val"]
        batch = self.parameters["batch_size"] or len(train)
        if batch > len(train):
            raise ValueError("batch_size exceeds the train split size")
        if self.optimizer.name == "skillopt":
            steps = self.parameters["num_epochs"] * ((len(train) + batch - 1) // batch)
            search_budget = len(val) + steps * (batch + len(val))
            model_budget = steps
        else:
            steps = self.parameters["iterations"]
            search_budget = steps * (batch + 2 * len(val))
            model_budget = 2 * steps
        if self.config.max_trials < search_budget + 2 * validation_count or self.config.max_proposals < model_budget:
            raise ValueError("Insufficient author model or trial budget for the selected mode and validation")
        return {"seed_candidate": self.projection.seed, **inputs,
                "parameters": {**self.parameters, "batch_size": batch}}
