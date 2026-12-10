"""Client for the Acme hub's local API."""

from __future__ import annotations

from typing import Any


class CannotConnect(Exception):
    """The hub couldn't be reached."""

    error_key = "cannot_connect"


class UnexpectedResponse(CannotConnect):
    """The hub answered with something we don't understand."""

    error_key = "unexpected_response"


class HubInStandby(CannotConnect):
    """The hub is asleep and only answers its wake endpoint."""

    error_key = "hub_in_standby"


def _subdevice_order(device: dict[str, Any]) -> tuple[int, str]:
    """Sort subdevices by slot, then name."""
    return device.get("slot", 0), device.get("name", "")


def read_device(transport: Any, host: str) -> dict[str, Any]:
    """Read the hub's device record."""
    code, body = transport.get(host, "/device/0")
    if code == 200 and isinstance(body, dict):
        body["subdevices"] = sorted(body.get("subdevices", []), key=_subdevice_order)
        return body
    raise UnexpectedResponse(f"{host} answered /device/0 with {code}")


def probe(transport: Any, host: str, token: str) -> dict[str, Any]:
    """Log in and read the device record."""
    transport.login(host, token)
    return read_device(transport, host)
