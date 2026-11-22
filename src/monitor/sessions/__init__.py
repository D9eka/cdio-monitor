"""Универсальный слой доступов, токенов и продления сессий."""

from monitor.sessions.base import AccessInfo, AccessProvider, AuthRevokedError, TransientAuthError
from monitor.sessions.browser_cookies import BrowserCookieSession, CookieSessionExpired
from monitor.sessions.oauth import OAuthRefreshStore
from monitor.sessions.registry import PROVIDERS, get_provider, list_providers, register_provider, unregister_provider

__all__ = [
    "AccessInfo",
    "AccessProvider",
    "AuthRevokedError",
    "BrowserCookieSession",
    "CookieSessionExpired",
    "OAuthRefreshStore",
    "PROVIDERS",
    "TransientAuthError",
    "get_provider",
    "list_providers",
    "register_provider",
    "unregister_provider",
]
