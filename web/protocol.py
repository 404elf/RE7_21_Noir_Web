"""Diff private snapshots already frozen by Room.deliver; never mutate either."""


def make_patch(previous, current):
    old, new = previous, current
    changes = {key: value for key, value in new.items()
               if key not in {"type", "revision", "players", "events", "reconnect_seconds"}
               and (key not in old or old[key] != value)}
    players = []
    for player, before in zip(new["players"], old["players"]):
        fields = {key: value for key, value in player.items()
                  if key not in {"id", "clock", "preparation"} and (key not in before or before[key] != value)}
        if fields:
            players.append({"id": player["id"], **fields})
    events = new.get("events", [])
    last = old.get("events", [])
    last_id = last[-1]["id"] if last else 0
    reset = (old.get("match_id") != new.get("match_id")
             or bool(events and (events[-1]["id"] < last_id
                                 or events[0]["id"] > last_id + 1)))
    return dict(type="patch", base_revision=previous["revision"],
                revision=current["revision"], changes=changes, players=players,
                events=events if reset else [e for e in events if e["id"] > last_id],
                events_reset=reset)
