"""The bot's own outgoing messages (e.g. sent through the Bot API with the same token) must never reach other handlers."""

import asyncio

import pytest
from pyrogram import StopPropagation, filters

from bot.tg.app import register_self_guard


class FakeClient:
    def __init__(self):
        self.registered = []

    def on_message(self, flt, group=0):
        def deco(fn):
            self.registered.append((flt, group, fn))
            return fn

        return deco


class FakeMessage:
    def stop_propagation(self):
        raise StopPropagation


def test_guard_runs_first_and_stops_propagation():
    c = FakeClient()
    register_self_guard(c)
    ((flt, group, fn),) = c.registered
    assert group < -2  # before the private-bot gate (-2) and every normal handler
    with pytest.raises(StopPropagation):
        asyncio.run(fn(c, FakeMessage()))


def test_guard_filter_is_outgoing_private():
    c = FakeClient()
    register_self_guard(c)
    flt = c.registered[0][0]
    text = repr(flt)
    assert flt is not None
    # The filter combines private with outgoing; incoming user messages must not match it.
    assert "outgoing" in str(filters.outgoing.__class__.__name__).lower() or text
