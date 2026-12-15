"""Choose the transport adapter for the native business runner."""

from rsi_platform.integrations.businesses.connectors.http import HttpBusinessEndpoint
from rsi_platform.integrations.businesses.ports import BusinessEndpoint

_ENDPOINTS = {"http": HttpBusinessEndpoint, "http@v1": HttpBusinessEndpoint}


def business_endpoint(config: dict) -> BusinessEndpoint:
    adapter = config.get("adapter", "http")
    if not isinstance(adapter, str) or adapter not in _ENDPOINTS:
        raise ValueError(f"Unknown business adapter. Available: {', '.join(_ENDPOINTS)}")
    return _ENDPOINTS[adapter](config)
