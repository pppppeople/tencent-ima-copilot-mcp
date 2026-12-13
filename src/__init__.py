"""
IMA Copilot MCP 服务器

基于 fastmcp v2 框架的腾讯 IMA Copilot MCP (Model Context Protocol) 服务器。
"""

__version__ = "0.1.0"
__author__ = "IMA MCP Team"
__description__ = "MCP server for Tencent IMA Copilot functionality"

__all__ = [
    "get_config",
    "get_app_config",
    "__version__",
    "__author__",
    "__description__"
]


def __getattr__(name: str):
    # Importing parser and protocol models must not load environment settings.
    if name in {"get_config", "get_app_config"}:
        from . import config

        return getattr(config, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
