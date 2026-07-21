"""Deterministic multi-hop chain detection over the entity graph (no LLM).

A chain follows data across services:
    service --writes--> table --reads--> (job|service) --produces--> topic
            --consumes--> service --writes--> table ...
Each detected chain later seeds one `flow` task whose payload carries the
ordered hops; the LLM describes the real end-to-end logic hop by hop.

Hop shape (also stored in the flow entity meta as `chain` for the web UI):
    {"kind": "service"|"job"|"table"|"topic", "name": str,
     "via_edge": str,       # edge kind connecting the previous hop ("" on the first)
     "frequency": str}      # actor hops only: "per request" | "continuous consumer"
                            #   | job schedule | "unknown"; "" on table/topic hops
Job hops carry an extra "service" key (the service that owns the job).
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections import defaultdict

from ..db import uj

MAX_NODES = 7    # actors + resources along one path — about 6 hops end to end
MAX_CHAINS = 20  # per project


def chain_key(hops: list[dict]) -> str:
    raw = "|".join(f"{h['kind']}:{h['name']}" for h in hops)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def detect_chains(con: sqlite3.Connection) -> list[dict]:
    """Returns [{"key": str, "hops": [hop, ...]}], deterministic order,
    deduped by node-set, capped at MAX_CHAINS. Tables are unified by NAME
    (each service maps its own copy of a shared table)."""
    svc = {r["id"]: r["name"] for r in con.execute(
        "SELECT id, name FROM services WHERE kind='internal' AND status='active'")}
    ents = {r["id"]: r for r in con.execute(
        "SELECT id, service_id, kind, name, meta FROM entities WHERE status='active'")}
    routes: dict[str, int] = defaultdict(int)
    for r in con.execute(
        "SELECT service_id FROM entities WHERE kind='route' AND status='active'"
    ):
        if r["service_id"] in svc:
            routes[svc[r["service_id"]]] += 1

    # actor node: ("service", name) or ("job", name)
    job_info: dict[tuple, tuple[str, str | None]] = {}  # job -> (service, schedule)
    consumer_services: set[str] = set()
    fwd_actor: dict[tuple, set] = defaultdict(set)  # actor -> {(resource, edge_kind)}
    fwd_res: dict[tuple, set] = defaultdict(set)    # resource -> {(actor, edge_kind)}

    def actor_for(ent) -> tuple | None:
        if ent is None or ent["service_id"] not in svc:
            return None
        if ent["kind"] == "job":
            a = ("job", ent["name"])
            job_info[a] = (svc[ent["service_id"]], uj(ent["meta"]).get("schedule"))
            return a
        return ("service", svc[ent["service_id"]])

    def service_of(a: tuple) -> str:
        return job_info[a][0] if a[0] == "job" else a[1]

    for e in con.execute(
        "SELECT src, dst, kind FROM edges "
        "WHERE kind IN ('writes','produces','reads','consumes')"
    ):
        s, d = ents.get(e["src"]), ents.get(e["dst"])
        if s is None or d is None:
            continue
        if e["kind"] in ("writes", "produces"):
            a = actor_for(s)
            if a and d["kind"] in ("table", "topic"):
                fwd_actor[a].add(((d["kind"], d["name"]), e["kind"]))
        elif e["kind"] == "reads":
            a = actor_for(s)  # src reads dst table: data flows table -> actor
            if a and d["kind"] == "table":
                fwd_res[("table", d["name"])].add((a, "reads"))
        elif e["kind"] == "consumes":
            a = actor_for(d)  # topic (src) is consumed by dst
            if a and s["kind"] == "topic":
                fwd_res[("topic", s["name"])].add((a, "consumes"))
                consumer_services.add(service_of(a))

    def freq(a: tuple) -> str:
        if a[0] == "job":
            return job_info[a][1] or "scheduled job"
        if routes.get(a[1]):
            return "per request"
        if a[1] in consumer_services:
            return "continuous consumer"
        return "unknown"

    chains: list[dict] = []
    seen: set[frozenset] = set()

    def emit(path: list[tuple[tuple, str]]) -> None:
        nodes = [n for n, _ in path]
        actors = [n for n in nodes if n[0] in ("service", "job")]
        # 2+ hops, crossing services, and at least one table in the path —
        # pure topic hops are already covered by the per-topic flow tasks
        if len(nodes) < 3 or len({service_of(a) for a in actors}) < 2 \
                or not any(n[0] == "table" for n in nodes):
            return
        node_set = frozenset(nodes)
        if node_set in seen:
            return
        seen.add(node_set)
        hops = []
        for n, via in path:
            if n[0] in ("service", "job"):
                h = {"kind": n[0], "name": n[1], "via_edge": via, "frequency": freq(n)}
                if n[0] == "job":
                    h["service"] = job_info[n][0]
            else:
                h = {"kind": n[0], "name": n[1], "via_edge": via, "frequency": ""}
            hops.append(h)
        chains.append({"key": chain_key(hops), "hops": hops})

    def walk(path: list[tuple[tuple, str]], visited: set) -> None:
        node, _ = path[-1]
        if len(path) >= MAX_NODES:
            emit(path)
            return
        extended = False
        if node[0] in ("service", "job"):
            for res, ek in sorted(fwd_actor.get(node, ())):
                if res not in visited:
                    extended = True
                    walk(path + [(res, ek)], visited | {res})
        else:
            prev = next(n for n, _ in reversed(path) if n[0] in ("service", "job"))
            for a, ek in sorted(fwd_res.get(node, ())):
                if a in visited:
                    continue
                # crossing a resource must change service — except a worker job
                # in the same service picking up the row ("row inserted -> worker")
                if service_of(a) == service_of(prev) and a[0] != "job":
                    continue
                extended = True
                walk(path + [(a, ek)], visited | {a})
        if not extended:
            emit(path)  # maximal path only — sub-paths would just repeat it

    for a in sorted(fwd_actor):
        walk([(a, "")], {a})
    chains.sort(key=lambda c: [h["name"] for h in c["hops"]])
    return chains[:MAX_CHAINS]
