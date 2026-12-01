"""The Reno Assessor for ``adk web``: a playground, not the real path.

Output here is not reconciled against a database or stored. See ``adk_apps/README.md``.
"""

from reno_agents.agents.assessor import build_assessor_agent
from reno_agents.config import get_settings

root_agent = build_assessor_agent(get_settings().assessor_model)
