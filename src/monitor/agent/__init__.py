"""ИИ-агент «Монитор»: Knowledge Wiki, мульти-провайдер LLM, рабочее пространство, навыки SKILL.md и MCP."""

from monitor.agent.digest import run_digest, start_digest_background, wiki_overview_stats
from monitor.agent.mcp import McpToolBridge, load_mcp_configs, probe_mcp_server, save_mcp_configs
from monitor.agent.providers import ProviderError, ProviderSpec, discover_providers, resolve_provider
from monitor.agent.runner import run_agent_stream
from monitor.agent.skills import Skill, delete_skill, get_skill, list_skills, save_skill
from monitor.agent.tools import AgentTool, Citation, CitationBook, list_tools, register_tool, unregister_tool

__all__ = [
    "AgentTool",
    "Citation",
    "CitationBook",
    "McpToolBridge",
    "ProviderError",
    "ProviderSpec",
    "Skill",
    "delete_skill",
    "discover_providers",
    "get_skill",
    "list_skills",
    "list_tools",
    "load_mcp_configs",
    "probe_mcp_server",
    "register_tool",
    "resolve_provider",
    "run_agent_stream",
    "run_digest",
    "save_mcp_configs",
    "save_skill",
    "start_digest_background",
    "unregister_tool",
    "wiki_overview_stats",
]
