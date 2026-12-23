"""Start after: a module waits, when it starts, until the ports of the modules it starts after accept a
connection (StartOrderCore in the app). Dependencies come from apps.json ("after") and from the owner.

The waits are kept out of the unit text, as the app keeps them out of its Spec: each unit runs
`homedroidd --wait-for <service>` before it starts, which reads the current waits from a file, so
changing a dependency never restarts the modules that wait for it.
"""

import json
import os
import socket
import time

TIMEOUT_S = 60
POLL_S = 0.5


def clean(ids) -> list[str]:
    out = []
    for i in ids:
        i = str(i).strip()
        if i and i not in out:
            out.append(i)
    return out


def find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    state: dict[str, int] = {}
    path: list[str] = []

    def visit(node):
        if state.get(node) == 2:
            return None
        if state.get(node) == 1:
            return path[path.index(node):] + [node]
        state[node] = 1
        path.append(node)
        for nxt in graph.get(node, []):
            c = visit(nxt)
            if c:
                return c
        path.pop()
        state[node] = 2
        return None

    for start in sorted(graph):
        c = visit(start)
        if c:
            return c
    return None


def merge(a: dict, b: dict) -> dict:
    return {k: clean(list(a.get(k, [])) + list(b.get(k, []))) for k in list(a) + [k for k in b if k not in a]}


def check(app_id: str, wanted, known: set[str], catalog: dict, user: dict) -> tuple[list[str], str | None, str | None]:
    """(list, problem, culprit): problem is "self", "unknown" or "cycle", or None when the list is fine."""
    lst = clean(wanted)
    for dep in lst:
        if dep == app_id:
            return lst, "self", dep
        if dep not in known:
            return lst, "unknown", dep
    others = {k: v for k, v in user.items() if k != app_id}
    cycle = find_cycle(merge(catalog, {**others, app_id: lst}))
    if cycle:
        return lst, "cycle", next((c for c in cycle if c != app_id), cycle[0])
    return lst, None, None


def effective(catalog: dict, user: dict, known: set[str]) -> dict[str, list[str]]:
    """Catalog and owner edges among [known]; a stored edge that would close a cycle is skipped."""
    out = {i: [] for i in sorted(known)}
    edges = []
    for src in (catalog, user):
        for i in sorted(src):
            for dep in src[i]:
                if i in known and dep in known and dep != i and (i, dep) not in edges:
                    edges.append((i, dep))
    for i, dep in edges:
        if dep in out[i]:
            continue
        out[i].append(dep)
        if find_cycle(out):
            out[i].remove(dep)
    return out


def waits(edges: dict, daemons_of: dict[str, list[str]], ports: dict[str, int]) -> dict[str, list[int]]:
    """Service name -> ports to wait for. An inactive dependency is skipped but its own dependencies count."""
    def active(i, seen):
        if i in seen:
            return []
        seen.add(i)
        if i in daemons_of:
            return [i]
        return [x for e in edges.get(i, []) for x in active(e, seen)]

    out = {}
    for i, names in daemons_of.items():
        seen = {i}
        deps = []
        for e in edges.get(i, []):
            for d in active(e, seen):
                if d not in deps:
                    deps.append(d)
        wait_ports = [ports[d] for d in deps if 0 < ports.get(d, 0) < 65536]
        if wait_ports:
            for n in names:
                out[n] = wait_ports
    return out


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def wait_for(service: str, waits_file: str, timeout: float = TIMEOUT_S) -> int:
    """Blocks until every port [service] waits for answers, or [timeout]; then the service starts anyway."""
    try:
        with open(waits_file, encoding="utf-8") as f:
            ports = json.load(f).get(service, [])
    except (OSError, ValueError):
        return 0
    deadline = time.monotonic() + timeout
    pending = [p for p in ports if isinstance(p, int)]
    while pending and time.monotonic() < deadline:
        pending = [p for p in pending if not port_open(p)]
        if pending:
            time.sleep(POLL_S)
    if pending:
        print(f"homedroid: {service} starts without waiting longer for port(s) {', '.join(map(str, pending))}", flush=True)
    return 0


def write_waits(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
