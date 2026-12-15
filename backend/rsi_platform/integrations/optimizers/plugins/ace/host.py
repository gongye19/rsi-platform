"""Prepare the data and budget for an original optimizer run."""

from rsi_platform.integrations.optimizers.host import AuthorSearch, SearchConfig
from rsi_platform.protocols.validation import positive


class AceSearch(AuthorSearch):
    def __init__(self, config: SearchConfig, reflection, launch):
        super().__init__(config, reflection, launch)
        if not config.trace_events:
            raise ValueError("Offline ACE requires a trace_events selection")
        playbook, = self.projection.seed.values()
        if not playbook.lstrip().startswith("## "):
            raise ValueError("Offline ACE requires a seeded Playbook beginning with a Markdown section heading")
        self.parameters = {
            "num_epochs": positive(self.options.pop("num_epochs", 1), "num_epochs", integer=True),
            "max_num_rounds": positive(self.options.pop("max_num_rounds", 1), "max_num_rounds", integer=True),
        }
        if self.options:
            raise ValueError("Offline ACE supports num_epochs and max_num_rounds")

    def plan(self, search_cases, validation_count):
        inputs = self.benchmark_inputs(search_cases)
        train, val = inputs["train"], inputs["val"]
        epochs = self.parameters["num_epochs"]
        reflections = self.parameters["max_num_rounds"]
        search_budget = epochs * ((2 + reflections) * len(train) + len(val))
        model_budget = epochs * (1 + reflections) * len(train)
        if self.config.max_trials < search_budget + 2 * validation_count or self.config.max_proposals < model_budget:
            raise ValueError("Insufficient author model or trial budget for offline ACE and validation")
        return {"seed_candidate": self.projection.seed, **inputs, "parameters": self.parameters}


STRATEGY = AceSearch
