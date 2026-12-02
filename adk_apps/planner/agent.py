"""The Reno Planner for ``adk web``: a playground, not the real path.

Output here is not reconciled against the catalog or stored. See ``adk_apps/README.md``.
"""

from reno_agents.agents.planner import build_planner_agent
from reno_agents.config import get_settings

root_agent = build_planner_agent(get_settings().planner_model)
