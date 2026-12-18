"""Prepare the data and budget for an original optimizer run."""

from rsi_platform.integrations.optimizers.host import SearchHost, SearchConfig
from rsi_platform.protocols.validation import positive


class GepaSearch(SearchHost):
    def __init__(self, config: SearchConfig, reflection, launch):
        super().__init__(config, reflection, launch)
        batch = positive(self.options.pop("reflection_minibatch_size", 3), "reflection_minibatch_size", integer=True)
        seed = self.options.pop("seed", 0)
        if type(seed) is not int or self.options:
            raise ValueError("GEPA accepts the parameters seed and reflection_minibatch_size")
        self.parameters = {"seed": seed, "reflection_minibatch_size": batch}

    def plan(self, search_cases, acceptance_count):
        inputs = self.benchmark_inputs(search_cases)
        val = inputs["val"]
        repeats = self.config.validation_repeats
        remaining = self.search_trial_budget(acceptance_count)
        # GEPA counts logical grades and checks its soft limit between rounds.
        # Reserve a full proposal round and conservatively bound earlier grades.
        round_cost = 2 * self.parameters["reflection_minibatch_size"] + len(val) * repeats
        metric_budget = (remaining - round_cost) // repeats + 1
        if metric_budget <= len(val):
            raise ValueError("Trial budget cannot fit the seed, a proposal round, and paired validation")
        bundle = self.config.native_bundle
        new_skills = {grant.id: bundle.skill_descriptions.get(grant.path) for grant in bundle.grants
                      if grant.create and grant.label == "skill"}
        return {
            **({"new_skills": new_skills} if new_skills else {}),
            "seed_candidate": self.projection.seed, **inputs, "metric_budget": metric_budget,
            "max_proposals": self.config.max_proposals, "parameters": self.parameters,
        }


STRATEGY = GepaSearch
