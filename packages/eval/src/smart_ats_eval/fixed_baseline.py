"""The fixed Baseline of Experiment 3 (docs/EVAL/experiment_plan.md §6): a workflow that always
runs parse -> score -> shortlist -> interview questions, whatever the state of the Job, with
no Rediscovery and no What-if Suggestion. It is the cost and time the Agent has to beat."""

import time
from collections.abc import Callable
from decimal import Decimal

from smart_ats_eval.experiment3 import CampaignRun
from smart_ats_eval.scenarios import Scenario
from smart_ats_scoring import scoring
from smart_ats_scoring.embedding import Embedder
from smart_ats_scoring.interview_questions import generate_interview_questions
from smart_ats_scoring.llm import Llm, UnusableResponse
from smart_ats_scoring.parsing import parse_cv, parse_job
from smart_ats_scoring.pricing import cost

CHAIN = (
    "parse_job",
    "parse_pending_cvs",
    "run_scoring",
    "draft_shortlist",
    "generate_interview_questions",
)


class FixedBaseline:
    name = "Baseline (fixed)"

    def __init__(
        self,
        extraction: Llm,
        reasoning: Llm,
        embedder: Embedder,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        """`extraction` parses, `reasoning` scores and writes the questions, as in the product."""
        self.extraction = extraction
        self.reasoning = reasoning
        self.embedder = embedder
        self.clock = clock

    def run(self, scenario: Scenario) -> CampaignRun:
        """Parse the JD and every Application's CV, score every Application, shortlist the best
        `target_count` by Total and write their questions: all of it again, whatever is
        already parsed or scored. The Campaign Brief is never read. Nothing in the ATS changes."""
        start = self.clock()
        spent = Decimal(0)
        jd = parse_job(scenario.job.jd_text, self.extraction)
        spent += cost(jd.usage)
        scored = []
        for application in scenario.applications:
            try:
                profile = parse_cv(application.cv.text, self.extraction)
                spent += cost(profile.usage)
                result = scoring.score(
                    jd.data,
                    profile.data,
                    application.cv.text,
                    scenario.job.jd_text,
                    self.reasoning,
                    self.embedder,
                    scenario.job.as_of,
                )
            except UnusableResponse as e:
                # One bad response costs its own Application only (FR-A1.2).
                # ponytail: the embedding call of a scoring cut off after it is lost with the
                # exception, so it goes uncounted.
                spent += cost(e.usage)
                continue
            spent += cost(result.usage)
            if result.embedding_usage:
                spent += cost(result.embedding_usage)
            scored.append((application.cv.id, result, profile))
        scored.sort(key=lambda item: (-item[1].total, item[0]))
        for _, result, profile in scored[: scenario.target_count]:
            try:
                questions = generate_interview_questions(
                    jd.data, profile.data, result.fit_gap_report, result.rubric, self.reasoning
                )
            except UnusableResponse as e:
                spent += cost(e.usage)
            else:
                spent += cost(questions.usage)
        return CampaignRun(CHAIN, float(spent), self.clock() - start)
