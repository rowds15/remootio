from datetime import datetime, timedelta

from custom_components.remootio import open_time as T
from custom_components.remootio.operation_tracker import OperationTracker


def ev(tracker, etype, cnt, t100, **kw):
    return tracker.process({"type": etype, "cnt": cnt, "t100ms": t100, **kw}, {})


def test_closing_after_warning_gives_exact_minutes():
    tr = OperationTracker()
    ev(tr, "StateChange", 1, 1000, state="open")
    ev(tr, "LeftOpen", 2, 4000, data={"timeOpen100ms": 3000})
    op = ev(tr, "StateChange", 3, 8200, state="closed")
    assert (op.event_type, op.attributes["minutes"]) == ("closed", 12)


def test_every_closing_reports_its_duration():
    tr = OperationTracker()
    ev(tr, "StateChange", 1, 1000, state="open")
    assert ev(tr, "StateChange", 2, 1520, state="closed").attributes["seconds"] == 52


def test_one_entry_grows_and_is_completed():
    at = datetime.fromisoformat("2026-12-26T15:17:00+00:00")
    ops = []
    T.add_operation(ops, {"at": at.isoformat(), "event_type": "left_open", "minutes": 5}, 10)
    assert not T.advance(ops, at + timedelta(minutes=9))
    assert T.advance(ops, at + timedelta(minutes=11)) and ops[0]["minutes"] == 15
    T.add_operation(ops, {"at": at.isoformat(), "event_type": "closed", "minutes": 22}, 10)
    assert len(ops) == 1 and ops[0]["minutes"] == 22 and "open" not in ops[0]


def test_sensor_counts_and_freezes():
    from unittest.mock import MagicMock
    from custom_components.remootio import recent_operations as R

    entry = MagicMock(entry_id="e")
    sensor = R.RemootioRecentOperationsSensor(entry, "1.2.3.4", None)
    sensor.hass = MagicMock()
    sensor.hass.data = {}
    sensor.async_write_ha_state = MagicMock()
    at = datetime.fromisoformat("2026-12-26T15:17:00+00:00")
    event = MagicMock(time_fired=at, data={"entry_id": "e", "event_type": "left_open", "minutes": 5})
    sensor._handle_operation(event)
    sensor._cover_state = lambda: "open"
    sensor._tick(at + timedelta(minutes=30))
    assert sensor.extra_state_attributes["operations"][0]["minutes"] == 30
    sensor._cover_state = lambda: "closed"
    sensor._tick(at + timedelta(minutes=200))
    op = sensor.extra_state_attributes["operations"][0]
    assert op["minutes"] == 30 and "open" not in op


def test_card_second_line():
    from custom_components.remootio.describe import card_fields

    def tr(key, **values):
        return {"card_duration": "durada: {duration}", "card_since": "Des de {start}",
                "card_more_than": "més de {duration}"}.get(key, key).format(**values)

    op = {"event_type": "left_open", "started_at": "2026-12-26T23:50:00+00:00", "minutes": 15, "open": True}
    assert card_fields(tr, op)["when_text"] == "Des de 26/12 23:50 · durada: 15 min"
    del op["open"]
    assert card_fields(tr, op)["when_text"] == "26/12 23:50 · durada: més de 15 min"
    op |= {"ended_at": "2026-12-27T00:20:00+00:00", "minutes": 30}
    assert card_fields(tr, op)["when_text"] == "26/12 23:50 – 27/12 00:20 · durada: 30 min"
    op |= {"seconds": 465, "minutes": 8}
    assert card_fields(tr, op)["when_text"].endswith("durada: 7 min 45 s")


def test_status_dir_only_when_asked(tmp_path):
    import os
    from custom_components.remootio import status_monitor as M

    folder = str(tmp_path / "remootio_events")
    M._read_blocking(folder, datetime.fromisoformat("2026-12-30T00:00:00+00:00"), False)
    assert not os.path.exists(folder)
    M._read_blocking(folder, datetime.fromisoformat("2026-12-30T00:00:00+00:00"), True)
    assert os.path.isdir(os.path.join(folder, "status"))


def test_short_left_open_keeps_counting():
    at = datetime.fromisoformat("2026-12-26T15:00:20+00:00")
    tr = OperationTracker()
    ev(tr, "StateChange", 1, 1000, state="open")
    op = ev(tr, "LeftOpen", 2, 1200, data={"timeOpen100ms": 200})
    ops = []
    T.add_operation(ops, {"at": at.isoformat(), "event_type": op.event_type, **op.attributes}, 10)
    assert ops[0]["open"] and ops[0]["seconds"] == 20
