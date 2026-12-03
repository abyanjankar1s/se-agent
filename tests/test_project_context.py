import pytest

import check_submission as cs
import prompt_router as pr
from conftest import FakeAPIError, make_prompt


BRIEF = "  Build a café tracker.\nKeep {{PROJECT_DESCRIPTION}} and [INTERACTION_MODE].\n"


def make_agent(tmp_path, role):
    path = tmp_path / "engineering.md"
    path.write_text(make_prompt("engineering", role), encoding="utf-8")
    return pr.discover_agents(tmp_path)["engineering"]


@pytest.mark.parametrize("placeholder", [
    "{{PROJECT_DESCRIPTION}}",
    "{{project_description}}",
    "{{Project_Description}}",
    "[PROJECT_DESCRIPTION]",
])
def test_description_slot_sends_exact_brief_once(tmp_path, model, placeholder):
    agent = make_agent(tmp_path, f"Brief: {placeholder}\nMode: [INTERACTION_MODE].")
    agent.run(BRIEF)
    _, system, user = model.agent_calls()[0]
    assert f"Brief: {BRIEF}\nMode: autonomous." in system
    assert (system + user).count(BRIEF) == 1


@pytest.mark.parametrize("prior_work", [None, [("earlier", "Previous design.")]])
def test_fallback_sends_exact_brief_with_or_without_prior_work(tmp_path, model, prior_work):
    markdown = "See [1], [Q-01], [project_description] and [Guide][project_description]."
    agent = make_agent(tmp_path, markdown)
    agent.run(BRIEF, prior_work=prior_work)
    _, system, user = model.agent_calls()[0]
    assert markdown in system
    assert (system + user).count(BRIEF) == 1
    assert ("Previous design." in user) == bool(prior_work)


def test_fallback_does_not_repeat_brief_already_in_prompt(tmp_path, model):
    brief = "Build a café tracker."
    agent = make_agent(tmp_path, f"Task for this project: {brief}")
    agent.run(brief)
    _, system, user = model.agent_calls()[0]
    assert (system + user).count(brief) == 1


def test_retry_reduces_only_earlier_work(tmp_path, model, monkeypatch):
    agent = make_agent(tmp_path, "Engineering role.")
    attempts = []
    original = model.create

    def create(**kwargs):
        attempts.append([message["content"] for message in kwargs["messages"]])
        if len(attempts) < 3:
            raise FakeAPIError(413)
        return original(**kwargs)

    monkeypatch.setattr(model, "create", create)
    agent.run(BRIEF, prior_work=[("earlier", "Previous design. " * 2000)])
    assert len(attempts) == 3
    assert all((system + user).count(BRIEF) == 1 for system, user in attempts)
    assert attempts[0][0] == attempts[1][0] == attempts[2][0]
    assert len(attempts[0][1]) > len(attempts[1][1]) > len(attempts[2][1])


def test_budget_counts_context_and_earlier_work_labels(tmp_path, model, monkeypatch):
    agent = make_agent(tmp_path, "Engineering role.")
    budget = 3000
    monkeypatch.setattr(pr, "INPUT_TOKEN_BUDGET", budget)
    brief = BRIEF * 35
    agent.run(brief, prior_work=[("earlier" * 70, "previous " * 3000)])
    _, system, user = model.agent_calls()[0]
    assert brief in system + user
    assert "middle omitted" in user
    assert len(system) + len(user) <= budget * pr.CHARS_PER_TOKEN


@pytest.mark.parametrize("role", ["Engineering role.", "Brief: {{PROJECT_DESCRIPTION}}"])
def test_oversized_mandatory_context_fails_before_model(tmp_path, model, monkeypatch, role):
    agent = make_agent(tmp_path, role)
    monkeypatch.setattr(pr, "INPUT_TOKEN_BUDGET", 100)
    with pytest.raises(pr.ModelCallError, match=r"engineering.*mandatory.*project description.*budget"):
        agent.run(BRIEF * 10)
    assert model.sent == []


@pytest.mark.parametrize("role", ["Engineering role.", "Brief: {{project_description}}"])
def test_checker_uses_same_budget_boundary_as_execution(tmp_path, model, monkeypatch, role):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    agent = make_agent(prompts, role)
    brief = make_prompt("student", "Build a cafe tracker.")
    path = tmp_path / "team01_project.md"
    path.write_text(brief, encoding="utf-8")
    agent.run(brief)
    _, system, user = model.agent_calls()[0]
    mandatory_chars = len(system) + len(user)
    assert brief in system + user

    def agent_row():
        result = cs.check_file(path, prompts)
        return next(row for row in result.rows if row[1] == "Agent engineering")

    fitting_budget = -(-mandatory_chars // pr.CHARS_PER_TOKEN)
    monkeypatch.setattr(pr, "INPUT_TOKEN_BUDGET", fitting_budget)
    assert agent_row()[0] == "WARN"  # fits, but there is little room for earlier work
    agent.run(brief)
    monkeypatch.setattr(pr, "INPUT_TOKEN_BUDGET", fitting_budget - 1)
    level, _, detail = agent_row()
    assert level == "FAIL"
    with pytest.raises(pr.ModelCallError) as error:
        agent.run(brief)
    assert detail == str(error.value)
    assert len(model.sent) == 2
