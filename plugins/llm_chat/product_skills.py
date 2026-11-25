"""Select native document Skills from the actual authorized registration snapshot."""

from pathlib import Path
from collections.abc import Iterable

from agno.skills import LocalSkills
from agno.skills.skill import Skill
from entari_plugin_llm.skills import SkillSelection

SKILLS_DIR = Path(__file__).with_name("skills")


def product_skills(tool_names: Iterable[str]) -> tuple[Skill, ...]:
    """Skill metadata limits discovery; it can never grant an executable tool."""
    names = frozenset(tool_names)
    skills = LocalSkills(str(SKILLS_DIR)).load()
    return tuple(
        skill for skill in skills
        if skill.allowed_tools and set(skill.allowed_tools) <= names and not skill.scripts
    )


def skill_selections(skills: Iterable[Skill]) -> list[SkillSelection]:
    return [SkillSelection(skill.source_path, "auto") for skill in skills]
