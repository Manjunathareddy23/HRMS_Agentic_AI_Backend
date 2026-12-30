"""Reusable Skills: versioned SKILL.md procedures that an agent loads only for the task in hand.

A skill can narrow its agent's tools but never add to them, so an edited or third-party skill
cannot widen what an agent is allowed to do.
"""

from dataclasses import dataclass
from pathlib import Path

import yaml

from ..agents.registry import AGENTS

SKILLS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    agent: str
    tools: tuple[str, ...]
    version: int
    instructions: str

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"


def load_skill(path: Path) -> Skill:
    _, front, body = path.read_text(encoding="utf-8").split("---", 2)
    meta = yaml.safe_load(front)
    skill = Skill(meta["name"], meta["description"], meta["agent"], tuple(meta["tools"]), int(meta["version"]), body.strip())
    if skill.name != path.parent.name or skill.agent not in AGENTS:
        raise ValueError(f"Skill '{path.parent.name}' has a wrong name or unknown agent.")
    extra = set(skill.tools) - set(AGENTS[skill.agent].tools)
    if extra:
        raise ValueError(f"Skill '{skill.name}' asks for tools its agent does not have: {', '.join(sorted(extra))}")
    return skill


SKILLS = {s.name: s for s in map(load_skill, sorted(SKILLS_DIR.glob("*/SKILL.md")))}
