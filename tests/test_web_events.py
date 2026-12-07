"""Delivery regressions: idle traffic, privacy, gaps, clocks and reconnects."""
import asyncio
import copy
import json
from types import SimpleNamespace

from test_web import act, consume, room_fixture
from web.config import ROOT, load_rules
from web.rooms import Room, RoomService
from web.protocol import make_patch


def test_bet_preview_matches_effects_without_revealing_add21_hidden_condition():
    room = room_fixture()
    gs = room.match.gs
    gs.active_trumps = [dict(name='Add 1', type='ADD', owner=1, val=1)]
    assert [p['stake'] for p in room.snapshot(1)['players']] == [1, 2]
    gs.active_trumps = [dict(name='Add21', type='ADD_21', owner=1, val=21)]
    gs.p1_hand = [10, 11]
    before = room.snapshot(2)
    assert before['players'][1]['stake'] is None
    assert room.snapshot(1)['players'][1]['stake'] == 22
    gs.p1_hand = [1, 11]  # Only the private card changes.
    assert room.snapshot(2) == before
    assert room.snapshot(1)['players'][1]['stake'] == 1
    gs.phase = 'RESULT'
    assert room.snapshot(2)['players'][1]['stake'] == 1


class Socket:
    def __init__(self):
        self.messages = []

    async def send_json(self, value):
        self.messages.append(copy.deepcopy(value))


def test_idle_room_sends_nothing_and_actions_send_private_patches():
    async def run():
        room = room_fixture()
        sockets = [Socket(), Socket()]
        for pid, socket in enumerate(sockets, 1):
            room.seats[pid].socket = socket
        await room.broadcast()
        caches = [SimpleNamespace(noir_state=copy.deepcopy(s.messages[0])) for s in sockets]
        full_size = sum(len(json.dumps(s.messages[0]).encode()) for s in sockets)
        for s in sockets:
            s.messages.clear()
        for _ in range(40):
            room.advance()
            await room.broadcast()
        assert not any(s.messages for s in sockets)
        pid = room.match.gs.turn
        act(room, pid, "DISCARD", index=0)
        await asyncio.gather(room.broadcast(), room.broadcast())
        for number, socket in enumerate(sockets, 1):
            assert len(socket.messages) == 1
            patch = socket.messages[0]
            assert patch["type"] == "patch"
            assert "rules" not in patch["changes"] and "timer" not in patch["changes"]
            assert len(patch["events"]) == 1 and patch["events"][0]["event"] == "discard"
            rebuilt = consume(caches[number - 1], patch)
            expected = room.snapshot(number)
            assert {key: rebuilt[key] for key in expected} == expected
            opponent = rebuilt["players"][2 - number]
            assert opponent["hand"][0] is None and opponent["trumps"] is None
        patch_size = sum(len(json.dumps(s.messages[0]).encode()) for s in sockets)
        assert patch_size < full_size / 2
        await room.deliver(1, sockets[0], force=True)
        assert sockets[0].messages[-1]["type"] == "state"
        assert sockets[0].messages[-1]["rules"] == room.rules
    asyncio.run(run())


def test_clock_calibration_is_small_and_at_most_once_per_five_seconds():
    async def run():
        now = [100.]
        room = Room("ABCDEFGH", "Host", load_rules(ROOT / "config.json"),
                    {"enabled": True, "mode": "turn", "turn_seconds": 30}, clock=lambda: now[0])
        room.join("Guest")
        sockets = [Socket(), Socket()]
        for pid, socket in enumerate(sockets, 1):
            room.seats[pid].socket = socket
            room.seats[pid].ready = True
        room.advance()
        await room.broadcast()
        for s in sockets:
            s.messages.clear()
        for _ in range(19):
            now[0] += .25
            await room.broadcast()
        assert not any(s.messages for s in sockets)
        now[0] += .25
        await room.broadcast()
        for s in sockets:
            assert len(s.messages) == 1
            assert s.messages[0]["type"] == "clock"
            assert not {"rules", "events", "hand", "trumps"} & s.messages[0].keys()
            assert len(json.dumps(s.messages[0])) < 600
    asyncio.run(run())


def test_old_socket_cannot_overwrite_the_reconnected_seat_baseline():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        class SlowSocket(Socket):
            async def send_json(self, value):
                entered.set()
                await release.wait()
                await super().send_json(value)
        room = room_fixture()
        old, new = SlowSocket(), Socket()
        room.seats[1].socket = old
        pending = asyncio.create_task(room.deliver(1, old))
        await entered.wait()
        room.detach(1, old)
        room.attach(1, new)
        release.set()
        await pending
        await room.deliver(1, new)
        assert len(new.messages) == 1 and new.messages[0]["type"] == "state"
        assert new.messages[0]["revision"] == room.revision
    asyncio.run(run())


def test_snapshot_is_frozen_before_a_slow_network_send():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        class SlowSocket(Socket):
            async def send_json(self, value):
                # Starlette serializes JSON before awaiting its network send.
                self.messages.append(copy.deepcopy(value))
                entered.set()
                await release.wait()
        room = room_fixture()
        socket = SlowSocket()
        room.seats[1].socket = socket
        room.match.gs.active_trumps = [{"name": "Shield", "type": "SHIELD", "owner": 1, "val": 2, "counter": 1}]
        pending = asyncio.create_task(room.deliver(1, socket))
        await entered.wait()
        room.match.gs.active_trumps[0]["counter"] = 2
        room.changed()
        release.set()
        await pending
        assert socket.messages[0]["active_trumps"][0]["counter"] == 1
        await room.deliver(1, socket)
        assert socket.messages[1]["changes"]["active_trumps"][0]["counter"] == 2
    asyncio.run(run())


def test_notification_drains_a_revision_that_arrives_during_send():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        class SlowSocket(Socket):
            async def send_json(self, value):
                await super().send_json(value)
                entered.set()
                await release.wait()

        room = room_fixture()
        socket = SlowSocket()
        room.seats[1].socket = socket
        room.notify(exclude=2)
        task = room.notifications[1]
        await entered.wait()
        room.match.gs.target_score = 24
        room.changed()
        room.notify(exclude=2)
        assert room.notifications[1] is task
        release.set()
        await asyncio.wait_for(task, .5)
        assert len(socket.messages) == 2
        assert socket.messages[-1]['revision'] == room.revision
        assert socket.messages[-1]['changes']['target'] == 24
    asyncio.run(run())


def test_patch_diff_does_not_mutate_frozen_inputs_and_ignores_live_clocks():
    room = room_fixture()
    old = copy.deepcopy(room.snapshot(1))
    new = copy.deepcopy(old)
    new['revision'] += 1
    new['reconnect_seconds'] = 12
    for player in new['players']:
        player['clock'], player['preparation'] = 3, 4
    saved = copy.deepcopy((old, new))
    patch = make_patch(old, new)
    assert patch['changes'] == {} and patch['players'] == [] and patch['events'] == []
    assert (old, new) == saved


def test_idle_rooms_wait_for_changes_and_active_untimed_rooms_do_not_poll():
    async def run():
        class ClosableSocket(Socket):
            async def close(self, **kwargs):
                pass

        service = RoomService(load_rules(ROOT / 'config.json'), {'enabled': False})
        room = service.create('Idle host')
        calls = 0
        advanced = asyncio.Event()
        original = room.advance

        def counted():
            nonlocal calls
            calls += 1
            original()
            advanced.set()

        room.advance = counted
        try:
            await asyncio.sleep(.25)
            assert calls == 1, 'An unchanged lobby should not keep polling'
            advanced.clear()
            room.join('Guest')
            await asyncio.wait_for(advanced.wait(), .5)
            for pid in (1, 2):
                room.attach(pid, ClosableSocket())
                room.command(pid, dict(type='ready', revision=room.revision))
            assert room.match.gs.phase == 'ACTION'
            await asyncio.sleep(.05)
            before = calls
            await asyncio.sleep(.25)
            assert calls == before, 'An untimed human turn should sleep until something changes'
            room.command(1, dict(type='action', action='DISCARD', index=0, revision=room.revision))
            advanced.clear()
            await asyncio.wait_for(advanced.wait(), .5)
            for pid, seat in room.seats.items():
                if seat.view is None or seat.view['revision'] != room.revision:
                    await asyncio.wait_for(room.notifications[pid], .5)
                assert seat.view['revision'] == room.revision
        finally:
            await service.close()
    asyncio.run(run())


def test_idle_wait_still_expires_a_short_lobby_on_time():
    async def run():
        service = RoomService(load_rules(ROOT / 'config.json'), {'enabled': False}, lobby_ttl=.05)
        room = service.create('Expiring host')
        await asyncio.wait_for(room.task, .5)
        assert room.closed and room.code not in service.rooms
        await service.close()
    asyncio.run(run())
