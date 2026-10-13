#!/usr/bin/env python3
"""End-to-end smoke test.

Starts all eight agents in-process, drives the orchestrator over real A2A
JSON-RPC, and writes the resulting PRD to ``out/``. Runs with
``SOURCEWORK_LLM__STUB=1`` so it needs no API key - the point is to prove the
wiring, transports, routing, schema validation and rendering all work.

    SOURCEWORK_LLM__STUB=1 python scripts/demo.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("SOURCEWORK_LLM__STUB", "1")
os.environ.setdefault("SOURCEWORK_LOG_LEVEL", "WARNING")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402

from sourcework.a2a_common import AgentPool, build_app  # noqa: E402
from sourcework.cli import AGENTS  # noqa: E402
from sourcework.models import InputRef, PRDRequest, PRDResult  # noqa: E402

SAMPLES = ROOT / "examples" / "sample_inputs"
OUT = ROOT / "out"


def ports_in_use() -> list[int]:
    """Agent ports something else already holds.

    Checked before starting, because the failure is silent and expensive: the
    stub agents cannot bind, the readiness probe below is answered by whatever
    *does* hold the ports, and the demo then drives that mesh - a running
    `sourcework app` with a real backend, spending real quota on the sample
    inputs. That happened for nine minutes against a desktop install before
    anybody noticed.
    """
    import importlib
    import socket

    # Asked by connecting, the way the e2e test asks: something *answering*
    # is the hazard. A trial bind would also trip on the TIME_WAIT sockets the
    # e2e suite leaves behind, which in CI run just before this.
    busy = []
    for name in AGENTS:
        port = importlib.import_module(AGENTS[name]).PORT
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                busy.append(port)
    return busy


Agent = tuple[uvicorn.Server, threading.Thread, int]


def start_agents() -> list[Agent]:
    import importlib

    agents = []
    for name in AGENTS:
        module = importlib.import_module(AGENTS[name])
        app = build_app(module.card(), module.executor())
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=module.PORT, log_level="error")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        agents.append((server, thread, module.PORT))
    return agents


def stop_agents(agents: list[Agent]) -> None:
    """Stop every agent and wait for it, before the interpreter does.

    Left to die with the process, the eight servers were daemon threads still
    inside their event loops while Python finalised - and on 3.11 that ended
    the process with a segfault two seconds after the demo had written its
    PRD, failing CI on a run that had succeeded. All are told first and joined
    after, so the shutdowns overlap instead of queueing.
    """
    for server, _, _ in agents:
        server.should_exit = True
    for _, thread, port in agents:
        thread.join(timeout=10)
        if thread.is_alive():
            print(f"agent on port {port} did not stop within 10s", file=sys.stderr)


async def wait_ready(ports: list[int], timeout: float = 30.0) -> None:
    import httpx

    deadline = time.time() + timeout
    async with httpx.AsyncClient(timeout=2.0) as http:
        while time.time() < deadline:
            try:
                results = await asyncio.gather(
                    *(http.get(f"http://127.0.0.1:{p}/healthz") for p in ports),
                    return_exceptions=True,
                )
                if all(not isinstance(r, Exception) and r.status_code == 200 for r in results):
                    return
            except Exception:  # noqa: BLE001, S110
                pass
            await asyncio.sleep(0.3)
    raise RuntimeError("agents did not come up in time")


async def main() -> int:
    busy = ports_in_use()
    if busy:
        print(
            f"Ports {', '.join(map(str, busy))} are already in use - a mesh is probably "
            "running (`sourcework app`, `serve-all`, the desktop app). The demo would drive "
            "that mesh, with whatever real model it is configured for, instead of its own "
            "stub agents. Stop it and run the demo again.",
            file=sys.stderr,
        )
        return 2
    agents = start_agents()
    try:
        await wait_ready([port for _, _, port in agents])
        return await generate()
    finally:
        # Off the event loop: joining blocks, and the servers' own loops are
        # the ones being waited on, not this one.
        await asyncio.to_thread(stop_agents, agents)


async def generate() -> int:
    async with AgentPool() as pool:
        found = await pool.discover()
        print("Mesh:")
        for name, skills in sorted(found.items()):
            print(f"  {name:<14} {', '.join(skills)}")
        print()

        request = PRDRequest(
            title="Self-service invoice reconciliation",
            inputs=[
                InputRef(uri=(SAMPLES / "kickoff.vtt").as_uri(), title="Kickoff meeting"),
                InputRef(uri=(SAMPLES / "requirements.md").as_uri(), title="Draft requirements"),
                InputRef(
                    uri="inline:note",
                    title="Requester note",
                    text="Finance wants this live before the year-end close.",
                ),
            ],
            audience="engineering and finance ops",
            template="standard",
            review_rounds=1,
            publish=False,
        )

        print(f"Generating '{request.title}' ...\n")
        started = time.perf_counter()
        data = await pool.call("orchestrator", "generate_prd", request)
        elapsed = time.perf_counter() - started

    result = PRDResult.model_validate(data)

    OUT.mkdir(exist_ok=True)
    (OUT / "prd.md").write_text(result.markdown, encoding="utf-8")
    (OUT / "prd.json").write_text(result.prd.model_dump_json(indent=2), encoding="utf-8")
    (OUT / "prd.storage.xhtml").write_text(result.confluence_storage or "", encoding="utf-8")

    print(f"Done in {elapsed:.1f}s")
    print(json.dumps(result.stats, indent=2, default=str))
    if result.review:
        print(f"\nReview: {result.review.verdict}, {len(result.review.findings)} finding(s)")
    print(f"\nWrote {OUT}/prd.md, prd.json, prd.storage.xhtml")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
