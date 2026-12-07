"""Repeatable CPU/idle benchmark; no public service, sockets or production data.

Normal and maximum-size fixtures are synthetic. JSON encoding is included in
delivery measurements; TCP, TLS, browser rendering and WAN latency are not.
"""
import argparse
import asyncio
import copy
import hashlib
import json
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from web.config import load_rules
from web.protocol import make_patch
from web.rooms import Room, RoomService


class EncodingSocket:
    def __init__(self):
        self.last_bytes = 0

    async def send_json(self, value):
        self.last_bytes = len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())

    async def close(self, **kwargs):
        pass


def fixture(dense):
    rules = load_rules(ROOT / 'config.json')
    if dense:
        rules['game_settings'].update(max_trumps_hand_size=100, max_active_trumps_on_table=100)
    room = Room('ABCDEFGH', 'Benchmark', rules, {'enabled': False})
    room.join('Opponent')
    for seat in room.seats.values():
        seat.socket, seat.ready = EncodingSocket(), True
    room.advance()
    gs = room.match.gs
    gs.p1_trumps = [('Shield', 'SHIELD', 1)] * (100 if dense else 8)
    if dense:
        gs.active_trumps = [dict(name='Shield', type='SHIELD', owner=1, val=1, counter=0) for _ in range(100)]
    for _ in range(80):
        room.match.record('hit', 1, drawn=[2])
    room.changed()
    return room


async def benchmark(iterations, idle_seconds):
    result = {'python': platform.python_version(), 'platform': platform.platform(),
              'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
              'tracked_worktree_changed': subprocess.run(['git', 'diff', '--quiet'], cwd=ROOT).returncode != 0,
              'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                                for name in ('web/protocol.py', 'web/rooms.py', 'web/app.py')},
              'iterations_per_batch': iterations, 'batches': 5, 'cases': {}}
    for label, dense in [('normal', False), ('dense_100', True)]:
        room = fixture(dense)
        previous = copy.deepcopy(room.snapshot(1))
        room.command(1, dict(type='action', action='DISCARD', index=0, revision=room.revision))
        current = copy.deepcopy(room.snapshot(1))
        patches, deliveries = [], []
        await room.broadcast()
        for _ in range(5):
            started = time.perf_counter_ns()
            for _ in range(iterations):
                make_patch(previous, current)
            patches.append((time.perf_counter_ns() - started) / iterations / 1000)
            started = time.perf_counter_ns()
            for command in range(iterations):
                # Replenish outside the command: each measured move is legal and
                # keeps a bounded hand without running out during repeated trials.
                room.match.gs.p1_trumps.append(('Shield', 'SHIELD', 1))
                room.command(1, dict(type='action', action='DISCARD', index=0, revision=room.revision))
                await room.deliver(1, room.seats[1].socket, action_result={'command_id': command + 1})
                await room.deliver(2, room.seats[2].socket)
            deliveries.append((time.perf_counter_ns() - started) / iterations / 1000)
        result['cases'][label] = {'patch_us_median': round(statistics.median(patches), 3),
                                 'move_two_deliveries_us_median': round(statistics.median(deliveries), 3),
                                 'patch_batches_us': [round(v, 3) for v in patches],
                                 'move_batches_us': [round(v, 3) for v in deliveries],
                                 'last_two_frames_bytes': sum(s.socket.last_bytes for s in room.seats.values())}
    service = RoomService(load_rules(ROOT / 'config.json'), {'enabled': False})
    idle = service.create('Idle benchmark')
    calls = 0
    advance = idle.advance

    def counted():
        nonlocal calls
        calls += 1
        advance()

    idle.advance = counted
    try:
        await asyncio.sleep(idle_seconds)
        result['idle'] = {'seconds': idle_seconds, 'advance_calls': calls}
    finally:
        await service.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--iterations', type=int, default=200)
    parser.add_argument('--idle-seconds', type=float, default=10.2)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not 1 <= args.iterations <= 10000 or not 0 < args.idle_seconds <= 60:
        parser.error('iterations must be 1–10000 and idle seconds must be >0 and <=60')
    result = asyncio.run(benchmark(args.iterations, args.idle_seconds))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + '\n', encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
