"""First-hop router guarantees (originally W3's bridge tests), now checked against the W1 intake router."""
import json
import os
import pathlib
import tempfile
from unittest.mock import AsyncMock

import pytest
from a2a.helpers import new_task
from a2a.types import TaskState

from common.envelope import TaskEnvelope
from harness.ingest import consumer, dispatch
from harness.ingest.dispatch import Dispatcher
from harness.ingest.memory import Memory
from harness.ingest.pipeline import case_id_for, process
from harness.ingest.vault import Vault
from harness.pool import CONFIG_PATH, Pool
from router.main import use_verified_directory


def event():
    return {"event_id": "event-123", "type": "carrier_invoice.received", "priority": "P0",
            "payload": {"case_id": "case-900", "invoice_amount": 987.32}}


@pytest.fixture
def tmp():
    return pathlib.Path(tempfile.mkdtemp())


@pytest.fixture
async def dead_pool(tmp):
    """Models unreachable: the pipeline still routes deterministically (PRD H11)."""
    cfg = tmp / "c.toml"
    cfg.write_text(CONFIG_PATH.read_text().replace("127.0.0.1:800", "127.0.0.1:1800"))
    pool = Pool(cfg)
    await pool.check_health()
    yield pool
    await pool.aclose()


async def test_first_hop_preserves_case_and_stable_event_identity(monkeypatch, tmp):
    sender = AsyncMock(return_value=new_task("task-1", "case-900", TaskState.TASK_STATE_SUBMITTED))
    monkeypatch.setattr(dispatch, "send_task", sender)
    env = TaskEnvelope(task_type="process_carrier_invoice", case_id="case-900", subject={"invoice_amount": 987.32},
                       priority="P0")
    res = await Dispatcher(tmp / "d.sqlite").send("event-123", "process_carrier_invoice", env)
    agent, sent_env, meta = sender.await_args.args
    assert agent == "carrier_ap" and res["task_id"] == "task-1" and sent_env.case_id == "case-900"
    assert meta.idempotency_key == "event:event-123" and meta.from_agent == "router" and meta.visited == []
    assert meta.correlation_id == "case-900" and meta.causation_id == "event-123"
    assert sent_env.subject["invoice_amount"] == 987.32


async def test_case_hint_is_not_an_authoritative_case(monkeypatch, dead_pool, tmp):
    value = event()
    value["payload"].pop("case_id")
    value["case_hint"] = "LOAD-900"
    assert case_id_for(value) is None
    sender = AsyncMock()
    monkeypatch.setattr(dispatch, "send_task", sender)
    from harness.ingest.context import ContextStore
    res = await process(dead_pool, Vault(tmp / "v.sqlite"), Dispatcher(tmp / "d.sqlite"), value,
                        memory=Memory(tmp / "m.sqlite"), context=ContextStore(""))
    assert res["status"] == "triage" and "case_hint is not authoritative" in res["route"]["reason"]
    sender.assert_not_awaited()


async def test_acceptance_must_preserve_the_case(monkeypatch, tmp):
    monkeypatch.setattr(dispatch, "send_task",
                        AsyncMock(return_value=new_task("task-1", "other-case", TaskState.TASK_STATE_SUBMITTED)))
    env = TaskEnvelope(task_type="process_carrier_invoice", case_id="case-900")
    with pytest.raises(dispatch.DispatchError, match="preserve case"):
        await Dispatcher(tmp / "d.sqlite").send("event-123", "process_carrier_invoice", env)


async def test_failed_admission_is_not_acknowledged(tmp):
    client = AsyncMock()
    statuses = iter([{"event_id": "event-123", "case_id": "case-900", "status": "dispatch_failed", "error": "x"},
                     {"event_id": "event-123", "case_id": "case-900", "status": "accepted"}])
    handler = AsyncMock(side_effect=lambda *a: next(statuses))
    kw = {"stream": "events", "group": "router", "triage": "triage", "handler": handler}
    await consumer._handle(client, None, None, None, b"1-0", event(), **kw)
    client.xack.assert_not_awaited()
    await consumer._handle(client, None, None, None, b"1-0", event(), **kw)
    client.xack.assert_awaited_once_with("events", "router", b"1-0")


def test_route_event_is_the_deterministic_first_hop(tmp):
    from router.main import route_event
    value = event()
    value["payload"]["remit_email"] = "billing@example-carrier.com"
    agent, env, meta = route_event(value, Vault(tmp / "v.sqlite"))
    assert agent == "carrier_ap" and env.case_id == "case-900" and env.task_type == "process_carrier_invoice"
    assert meta.idempotency_key == "event:event-123" and meta.from_agent == "router" and meta.visited == []
    assert env.subject["invoice_amount"] == 987.32
    assert env.subject["remit_email"].startswith("[[EMAIL_")      # rules-layer redaction still applies
    with pytest.raises(ValueError, match="resolve a case_id"):
        route_event({**value, "payload": {"invoice_amount": 1.0}, "case_hint": "LOAD-900"})


# Dispatch telemetry (W2 record_dispatch, originally on the bridge router), against the W1 consumer.

async def test_dispatch_persistence_failure_keeps_accepted_event_pending(monkeypatch):
    client = AsyncMock()
    handler = AsyncMock(return_value={"event_id": "event-123", "case_id": "case-900", "status": "accepted",
                                      "route": {"reason": "7.3 table"},
                                      "dispatch": {"agent": "carrier_ap", "skill": "process_carrier_invoice",
                                                   "task_id": "task"}})
    telemetry = AsyncMock(side_effect=RuntimeError("telemetry unavailable"))
    monkeypatch.setattr(consumer, "record_dispatch", telemetry)
    with pytest.raises(RuntimeError):
        await consumer._handle(client, None, None, None, b"1-0", event(), stream="events", group="router",
                               triage="triage", handler=handler)
    client.xack.assert_not_awaited()
    assert telemetry.call_args.args[2] == "accepted" and telemetry.call_args.kwargs["task_id"] == "task"


async def test_gps_is_acknowledged_without_telemetry(monkeypatch):
    client = AsyncMock()
    telemetry = AsyncMock()
    monkeypatch.setattr(consumer, "record_dispatch", telemetry)
    handler = AsyncMock(return_value={"event_id": "gps-1", "case_id": None, "status": "not_routed",
                                      "route": {"reason": "gps.ping is not routed (7.3)"}})
    await consumer._handle(client, None, None, None, b"1-0", {"event_id": "gps-1", "type": "gps.ping"},
                           stream="events", group="router", triage="triage", handler=handler)
    telemetry.assert_not_awaited()
    client.xack.assert_awaited_once()


async def test_malformed_intake_records_triage_before_dead_letter(monkeypatch):
    from unittest.mock import MagicMock

    from harness.ingest.pipeline import BadEvent
    client = AsyncMock()
    pipe = AsyncMock()
    pipe.xadd, pipe.xack = MagicMock(), MagicMock()
    client.pipeline = MagicMock(return_value=pipe)
    pipe.__aenter__.return_value = pipe
    telemetry = AsyncMock()
    monkeypatch.setattr(consumer, "record_dispatch", telemetry)
    handler = AsyncMock(side_effect=BadEvent("event needs event_id and type"))
    await consumer._handle(client, None, None, None, b"1-0", {}, stream="events", group="router",
                           triage="triage", handler=handler)
    assert telemetry.call_args.args[2] == "triage"
    pipe.xadd.assert_called_once()
    pipe.execute.assert_awaited_once()


async def test_dispatch_uses_router_identity_and_redis_queue_time(monkeypatch):
    from unittest.mock import MagicMock

    from harness.ingest import telemetry
    db = MagicMock(disabled=False)
    db.mutate = AsyncMock()
    factory = MagicMock(return_value=db)
    monkeypatch.setattr(telemetry, "SpacetimeClient", factory)
    await telemetry.record_dispatch(b"1000-0", {}, "triage", "missing event", received_ms=1123)
    factory.assert_called_once_with(actor="router")
    payload = db.mutate.call_args.args[1]
    assert payload["write_id"] == "dispatch:1000-0:triage" and payload["event_id"] == "redis:1000-0"
    assert payload["queue_ms"] == 123 and payload["case_id"] == ""


# ---- verified carrier directory (SOURCE_DATA_PATH) ----
SPOOFED = {"carrier_id": "C1", "invoice_carrier_usdot": "999", "remit_to": {"name": "Someone Else"}}


def export(path):
    path.write_text(json.dumps({"companies": {"C1": {"legal_name": "Real Carrier LLC", "usdot": "123"}}}))


@pytest.fixture
def source_env(monkeypatch, tmp):
    """No configured path, the Maincloud backend, and an ingest data directory of our own."""
    monkeypatch.setenv("SOURCE_DATA_PATH", "")   # restored afterwards; the router assigns it
    monkeypatch.setenv("SOURCE_DATA_BACKEND", "spacetime")
    monkeypatch.setenv("SOURCE_EXPORT_PATH", "")
    monkeypatch.setenv("SIM_DATA_DIR", str(tmp))
    return monkeypatch


def test_unset_source_path_uses_the_export_ingest_writes(source_env, tmp, caplog):
    export(tmp / "source.json")
    with caplog.at_level("INFO", logger="router"):
        assert use_verified_directory() == 1
    assert "1 verified companies" in caplog.text
    notes = Memory(tmp / "m.sqlite").identity_signals("carrier_invoice.received", SPOOFED)
    assert len(notes) == 2 and all("directory" in note for note in notes)


def test_configured_source_path_wins_over_the_local_export(source_env, tmp):
    export(tmp / "source.json")
    other = tmp / "elsewhere.json"
    other.write_text(json.dumps({"companies": {"C1": {"usdot": "999"}, "C2": {"usdot": "5"}}}))
    source_env.setenv("SOURCE_DATA_PATH", str(other))
    assert use_verified_directory() == 2
    assert os.environ["SOURCE_DATA_PATH"] == str(other)


@pytest.mark.parametrize("content", [None, "{", "[]", "{}", '{"companies": {}}', '{"companies": []}'])
def test_missing_or_empty_directory_is_logged(source_env, tmp, caplog, content):
    if content is not None:
        (tmp / "source.json").write_text(content)
    assert use_verified_directory() == 0
    assert "no verified carrier directory" in caplog.text


def test_directory_written_after_the_router_starts_is_picked_up(source_env, tmp):
    assert use_verified_directory() == 0
    memory = Memory(tmp / "m.sqlite")
    assert memory.identity_signals("carrier_invoice.received", SPOOFED) == []
    export(tmp / "source.json")
    assert len(memory.identity_signals("carrier_invoice.received", SPOOFED)) == 2
