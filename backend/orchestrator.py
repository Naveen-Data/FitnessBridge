from dataclasses import dataclass

from coach import answer, as_text, caption, keywords, review


@dataclass(frozen=True)
class SpecialistAgent:
    name: str
    topic: str
    instructions: str


SPECIALISTS = (
    SpecialistAgent(
        "Recovery",
        "recovery",
        "Explain sleep, HRV, and resting-heart-rate facts conservatively. Do not diagnose.",
    ),
    SpecialistAgent(
        "Nutrition",
        "nutrition",
        "Explain logged nutrition facts and mention missing meal records. Do not prescribe a diet.",
    ),
    SpecialistAgent(
        "Training",
        "training",
        "Explain training and activity facts. Suggest conservative changes and prioritize good form.",
    ),
    SpecialistAgent(
        "Weight",
        "weight",
        "Explain body-weight facts in the context of the saved goal. Avoid judging a single reading.",
    ),
)


def selected_agents(message: str) -> list[SpecialistAgent]:
    prompt = message.lower()
    matches = [
        agent
        for agent in SPECIALISTS
        if any(word in prompt for word in keywords[agent.topic])
    ]
    return matches or list(SPECIALISTS)


def orchestrate(
    days: list[dict], goals: dict, period: str, message: str = ""
) -> dict:
    agents = selected_agents(message)
    effective_period = (
        "weekly" if period == "weekly" or "week" in message.lower() else period
    )
    found = review(days, goals, effective_period, [agent.topic for agent in agents])
    summary = as_text(found, effective_period)
    instructions = (
        "Answer briefly using only the supplied FitnessBridge facts. Never diagnose "
        "or prescribe. Wearable data is approximate. Mention missing data.\n"
        + "\n".join(f"{agent.name}: {agent.instructions}" for agent in agents)
    )
    return {
        **answer(summary, system_prompt=instructions, question=message),
        "caption": caption(effective_period),
        "weekly": effective_period == "weekly",
        "sections": found,
    }
