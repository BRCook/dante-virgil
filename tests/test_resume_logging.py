"""A member that restarts during a group session logs again, into the same log (and one that missed the start joins)."""

import asyncio
import dataclasses
import json
import tarfile
import time

from tests.test_daemon import make_pair
from virgil.daemon import Daemon, Peer
from virgil.recording import Session

STAMP = "20261201-002336"


def _session(tmp_path, clock):
    return Session("Box B", status=lambda: {"state": "follower"}, graphs=lambda since: [], diagnostics=lambda: {},
                   root=tmp_path, units=None, clock=clock)


def test_a_restarted_member_carries_on_the_same_log(tmp_path):
    now = [1000.0]

    async def scenario():
        first = _session(tmp_path, lambda: now[0])
        name = await first.start(STAMP, group=True)
        (first.folder / "status.jsonl").write_text(json.dumps({"t": 1000.0, "status": {}}) + "\n")
        first.note("before the outage")
        first._task.cancel()  # virgild loses power: nothing is stopped or packed
        now[0] = 4600.0
        again = _session(tmp_path, lambda: now[0])
        assert await again.start(STAMP, group=True, resume=True) == name
        assert again.since == 1000.0 and again.notes == 2  # its events date from the session's real start
        return name, await again.stop()

    name, archive = asyncio.run(scenario())
    with tarfile.open(tmp_path / archive) as tar:
        notes = tar.extractfile(f"{name}/notes.log").read().decode()
        status = tar.extractfile(f"{name}/status.jsonl").read().decode()
    assert "before the outage" in notes and "Logging resumed after this Virgil restarted" in notes
    assert '"t": 1000.0' in status


def test_resuming_without_a_folder_starts_afresh(tmp_path):
    async def scenario():
        s = _session(tmp_path, time.time)
        name = await s.start(STAMP, group=True, resume=True)
        notes = s.notes
        await s.stop()
        return name, notes

    name, notes = asyncio.run(scenario())
    assert name.startswith(f"virgil-{STAMP}") and notes == 0


class _Recording:
    active, group, stamp, folder = True, True, STAMP, None


def _coordinator(tmp_path, b_logging):
    paths, identities, configs = make_pair(tmp_path)
    a, b = Daemon(paths["A"], identities["A"]), Daemon(paths["B"], identities["B"])
    a.recording, a.recording_here = _Recording(), True
    beat = dataclasses.replace(b.heartbeat(), recording={"active": True, "size": 1} if b_logging else None)
    a.peers[b.config.id] = Peer(beat, time.monotonic())
    calls = []

    async def member_call(virgil_id, method, path, body=None, **kwargs):
        calls.append(body)
        return {"name": f"virgil-{STAMP}-Box-B"}

    a._member_call = member_call
    return a, b, calls


def test_the_coordinator_restarts_a_members_logging(tmp_path):
    a, b, calls = _coordinator(tmp_path, b_logging=False)
    a.recording_members = [b.config.id]  # B was logging, then restarted
    assert asyncio.run(a.resume_members(now=100.0)) == [b.config.id]
    assert calls == [{"action": "start", "stamp": STAMP, "resume": True}]
    assert any("restarted, and its logging resumed" in e["title"] for e in a.events.recent)
    assert asyncio.run(a.resume_members(now=110.0)) == [] and len(calls) == 1  # not again so soon


def test_a_member_that_missed_the_start_joins(tmp_path):
    a, b, calls = _coordinator(tmp_path, b_logging=False)
    a.recording_members = []
    asyncio.run(a.resume_members(now=100.0))
    assert a.recording_members == [b.config.id]
    assert any("started logging, after the session began" in e["title"] for e in a.events.recent)


def test_members_already_logging_and_non_coordinators_are_left_alone(tmp_path):
    a, b, calls = _coordinator(tmp_path, b_logging=True)
    a.recording_members = [b.config.id]
    assert asyncio.run(a.resume_members(now=100.0)) == [] and calls == []
    a, b, calls = _coordinator(tmp_path / "x", b_logging=False)
    a.recording_here = False  # a member's part of someone else's session
    assert asyncio.run(a.resume_members(now=100.0)) == [] and calls == []
