"""Base entity for Blind Control."""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .controller import BlindController


class BlindControlEntity(Entity):
    """Entity bound to a controller; pushed, never polled.

    The controller notifies every entity on each evaluation, which can be
    every few seconds when a condition entity (e.g. a lux sensor) is noisy.
    Each entity writes its state only when something visible changed, so the
    recorder does not store a row per evaluation. Attributes listed in
    ``_volatile_attributes`` (timestamps, sun angles, ...) change all the time
    and do not count as a change on their own; they are refreshed at most once
    per update interval.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _volatile_attributes: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, controller: BlindController, key: str) -> None:
        """Initialise."""
        self.controller = controller
        entry = controller.entry
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Blind Control",
            model=f"{len(controller.covers)} cover(s)",
            entry_type=DeviceEntryType.SERVICE,
        )
        self._written: tuple[Any, dict[str, Any] | None] | None = None
        self._written_at: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to controller updates."""
        self.async_on_remove(self.controller.async_add_listener(self._controller_updated))

    def _snapshot(self) -> tuple[Any, dict[str, Any] | None]:
        attrs = self.extra_state_attributes
        return self.state, None if attrs is None else dict(attrs)

    @callback
    def _controller_updated(self) -> None:
        state, attrs = snapshot = self._snapshot()
        now = dt_util.utcnow()
        if self._written is not None and self._written_at is not None:
            if snapshot == self._written:
                return
            old_state, old_attrs = self._written
            stable_attrs_equal = _without(attrs, self._volatile_attributes) == _without(
                old_attrs, self._volatile_attributes
            )
            if (
                state == old_state
                and stable_attrs_equal
                and now - self._written_at < self.controller.update_interval
            ):
                return
        self._written, self._written_at = snapshot, now
        self.async_write_ha_state()


def _without(attrs: dict[str, Any] | None, keys: frozenset[str]) -> dict[str, Any] | None:
    if attrs is None or not keys:
        return attrs
    return {k: v for k, v in attrs.items() if k not in keys}
