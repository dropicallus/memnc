from memnc import roles
from memnc.schema import Role


def test_coder_prompt_carries_docs_and_roadmap_acceptance():
    prompt = roles.SYSTEM_PROMPTS[Role.CODER]
    assert "ACCEPTANCE" in prompt
    assert "docs/roadmap.md" in prompt
    assert "docs/log/roadmap-log.md" in prompt
    assert "update the documentation" in prompt.lower()


def test_critic_prompt_checks_docs_and_roadmap():
    prompt = roles.SYSTEM_PROMPTS[Role.CRITIC]
    assert "DOCUMENTATION CHECK" in prompt
    assert "ROADMAP CHECK" in prompt
    assert "docs/roadmap.md" in prompt
    assert "docs/log/roadmap-log.md" in prompt
