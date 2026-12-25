"""Parser e análise de thread dumps no formato do ``jstack`` (HotSpot/OpenJDK).

O parser é tolerante: linhas desconhecidas são ignoradas, threads sem linha
de estado (ex.: threads internas da VM) entram como ``UNKNOWN`` e frames são
guardados como texto, sem tentar interpretar bytecode.

Detecções implementadas:

- contagem de threads por estado (RUNNABLE, BLOCKED, WAITING, ...);
- deadlock por ciclo no grafo "espera por" (wait-for graph), cobrindo
  monitores (``waiting to lock``) e sincronizadores próprios
  (``parking to wait for`` + ``Locked ownable synchronizers``);
- grupos de threads bloqueadas esperando o mesmo lock;
- pools inferidos pelo nome da thread, com heurística de saturação;
- stacks repetidas (assinatura = primeiros frames);
- comparação de dois dumps (threads presas no mesmo stack).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

_HEADER_RE = re.compile(r'^"([^"]+)"\s*(.*)$')
_STATE_RE = re.compile(r"java\.lang\.Thread\.State:\s+([A-Z_]+)(?:\s+\(([^)]*)\))?")
_FRAME_RE = re.compile(r"^\s+at\s+(.+)$")
_LOCK_RE = re.compile(
    r"^\s+-\s+(locked|waiting to lock|waiting on|parking to wait for)\s+"
    r"<(0x[0-9a-fA-F]+)>\s*(?:\(a\s+([^)]+)\))?"
)
_OWNABLE_RE = re.compile(
    r"^\s+-\s+<(0x[0-9a-fA-F]+)>\s*(?:\(a\s+([^)]+)\))?"
)
_TID_RE = re.compile(r"\btid=(0x[0-9a-fA-F]+)")
_NID_RE = re.compile(r"\bnid=(0x[0-9a-fA-F]+)")

#: Estados considerados "ocupados" para a heurística de saturação de pool.
BUSY_STATES = {"RUNNABLE", "BLOCKED"}


@dataclass(frozen=True)
class LockRef:
    """Referência a um lock/monitor citado no dump."""

    address: str
    class_name: Optional[str] = None

    def to_dict(self) -> dict:
        return {"address": self.address, "class_name": self.class_name}


@dataclass
class ThreadInfo:
    name: str
    state: str = "UNKNOWN"
    state_detail: Optional[str] = None
    tid: Optional[str] = None
    nid: Optional[str] = None
    stack: list[str] = field(default_factory=list)
    locks_held: list[LockRef] = field(default_factory=list)
    ownable_synchronizers: list[LockRef] = field(default_factory=list)
    waiting_to_lock: Optional[LockRef] = None
    waiting_on: Optional[LockRef] = None
    parking_for: Optional[LockRef] = None

    @property
    def top_frame(self) -> Optional[str]:
        return self.stack[0] if self.stack else None

    def stack_signature(self, depth: int = 8) -> tuple[str, ...]:
        return tuple(self.stack[:depth])

    def all_held_addresses(self) -> set[str]:
        held = {lock.address for lock in self.locks_held}
        held.update(lock.address for lock in self.ownable_synchronizers)
        return held

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "state": self.state,
            "state_detail": self.state_detail,
            "tid": self.tid,
            "nid": self.nid,
            "top_frame": self.top_frame,
            "stack": list(self.stack),
            "locks_held": [lock.to_dict() for lock in self.locks_held],
            "ownable_synchronizers": [
                lock.to_dict() for lock in self.ownable_synchronizers
            ],
            "waiting_to_lock": self.waiting_to_lock.to_dict()
            if self.waiting_to_lock
            else None,
            "waiting_on": self.waiting_on.to_dict() if self.waiting_on else None,
            "parking_for": self.parking_for.to_dict() if self.parking_for else None,
        }


def parse_thread_dump(text: str) -> list[ThreadInfo]:
    """Faz o parse de um thread dump ``jstack`` e devolve as threads.

    Linhas fora de um bloco de thread (cabeçalho do dump, seção
    "Found one Java-level deadlock:", comentários de amostras) são
    ignoradas — o deadlock é detectado pelo grafo, não pelo texto da JVM.
    """
    threads: list[ThreadInfo] = []
    current: Optional[ThreadInfo] = None
    in_ownable_section = False

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        header = _HEADER_RE.match(line)
        if header:
            current = ThreadInfo(name=header.group(1))
            rest = header.group(2)
            tid = _TID_RE.search(rest)
            nid = _NID_RE.search(rest)
            current.tid = tid.group(1) if tid else None
            current.nid = nid.group(1) if nid else None
            threads.append(current)
            in_ownable_section = False
            continue
        if current is None:
            continue

        state = _STATE_RE.search(line)
        if state:
            current.state = state.group(1)
            current.state_detail = state.group(2)
            continue

        if "Locked ownable synchronizers:" in line:
            in_ownable_section = True
            continue

        lock = _LOCK_RE.match(line)
        if lock:
            kind, address, class_name = lock.group(1), lock.group(2), lock.group(3)
            ref = LockRef(address=address, class_name=class_name)
            if kind == "locked":
                current.locks_held.append(ref)
            elif kind == "waiting to lock":
                current.waiting_to_lock = ref
            elif kind == "waiting on":
                current.waiting_on = ref
            elif kind == "parking to wait for":
                current.parking_for = ref
            continue

        if in_ownable_section:
            ownable = _OWNABLE_RE.match(line)
            if ownable:
                current.ownable_synchronizers.append(
                    LockRef(address=ownable.group(1), class_name=ownable.group(2))
                )
                continue
            if line.strip() and not line.startswith((" ", "\t")):
                in_ownable_section = False

        frame = _FRAME_RE.match(line)
        if frame:
            current.stack.append(frame.group(1).strip())

    return threads


def _lock_owners(threads: list[ThreadInfo]) -> dict[str, ThreadInfo]:
    owners: dict[str, ThreadInfo] = {}
    for thread in threads:
        for address in thread.all_held_addresses():
            owners.setdefault(address, thread)
    return owners


def _wait_for_edges(
    threads: list[ThreadInfo],
) -> dict[str, tuple[str, LockRef]]:
    """Arestas thread -> (dono do lock esperado, lock).

    Só entram esperas que seguram o dono: ``waiting to lock`` (monitor) e
    ``parking to wait for`` quando o alvo é um sincronizador próprio detido
    por outra thread (ex.: ReentrantLock). ``waiting on`` (Object.wait) e
    parking em Condition liberam o monitor, então não geram aresta.
    """
    owners = _lock_owners(threads)
    edges: dict[str, tuple[str, LockRef]] = {}
    for thread in threads:
        target: Optional[LockRef] = thread.waiting_to_lock
        if target is None and thread.parking_for is not None:
            owner = owners.get(thread.parking_for.address)
            if owner is not None and owner.name != thread.name:
                target = thread.parking_for
        if target is None:
            continue
        owner = owners.get(target.address)
        if owner is not None and owner.name != thread.name:
            edges[thread.name] = (owner.name, target)
    return edges


def find_deadlocks(threads: list[ThreadInfo]) -> list[dict]:
    """Detecta ciclos no grafo wait-for. Cada ciclo é um deadlock."""
    edges = _wait_for_edges(threads)
    by_name = {thread.name: thread for thread in threads}
    deadlocks: list[dict] = []
    seen_cycles: set[frozenset[str]] = set()
    visited_global: set[str] = set()

    for start in edges:
        if start in visited_global:
            continue
        path: list[str] = []
        position: dict[str, int] = {}
        node: Optional[str] = start
        while node is not None and node in edges and node not in visited_global:
            if node in position:
                cycle = path[position[node] :]
                key = frozenset(cycle)
                if key not in seen_cycles:
                    seen_cycles.add(key)
                    deadlocks.append(
                        {
                            "threads": [
                                {
                                    "name": name,
                                    "state": by_name[name].state,
                                    "waiting_for_lock": edges[name][1].to_dict(),
                                    "held_by": edges[name][0],
                                    "top_frame": by_name[name].top_frame,
                                }
                                for name in cycle
                            ]
                        }
                    )
                break
            position[node] = len(path)
            path.append(node)
            node = edges[node][0]
        visited_global.update(path)

    return deadlocks


def blocked_groups(threads: list[ThreadInfo], min_waiters: int = 2) -> list[dict]:
    """Grupos de threads esperando o mesmo lock (contenção)."""
    owners = _lock_owners(threads)
    groups: dict[str, list[ThreadInfo]] = defaultdict(list)
    lock_refs: dict[str, LockRef] = {}
    for thread in threads:
        target = thread.waiting_to_lock
        if target is None and thread.parking_for is not None:
            if thread.parking_for.address in owners:
                target = thread.parking_for
        if target is not None:
            groups[target.address].append(thread)
            lock_refs[target.address] = target

    result = []
    for address, waiters in groups.items():
        if len(waiters) < min_waiters:
            continue
        owner = owners.get(address)
        result.append(
            {
                "lock": lock_refs[address].to_dict(),
                "waiters": [thread.name for thread in waiters],
                "waiter_count": len(waiters),
                "owner": owner.name if owner else None,
                "owner_state": owner.state if owner else None,
                "owner_top_frame": owner.top_frame if owner else None,
            }
        )
    result.sort(key=lambda item: item["waiter_count"], reverse=True)
    return result


def infer_pool_name(thread_name: str) -> str:
    """Remove sufixo numérico: ``http-nio-8080-exec-12`` -> ``http-nio-8080-exec``."""
    return re.sub(r"[-_ ]?\d+$", "", thread_name).strip("-_ ") or thread_name


def analyze_pools(threads: list[ThreadInfo], min_pool_size: int = 3) -> list[dict]:
    """Agrupa threads em pools pelo nome e aplica heurística de saturação.

    Saturado (heurística declarada): pool com >= 4 threads e >= 80% delas
    RUNNABLE ou BLOCKED. É um sinal para investigar, não uma prova: pool
    RUNNABLE pode estar trabalhando normalmente.
    """
    pools: dict[str, list[ThreadInfo]] = defaultdict(list)
    for thread in threads:
        pools[infer_pool_name(thread.name)].append(thread)

    result = []
    for pool_name, members in pools.items():
        if len(members) < min_pool_size:
            continue
        states = Counter(thread.state for thread in members)
        busy = sum(states.get(state, 0) for state in BUSY_STATES)
        busy_ratio = busy / len(members)
        result.append(
            {
                "pool": pool_name,
                "size": len(members),
                "states": dict(sorted(states.items())),
                "busy": busy,
                "busy_ratio": round(busy_ratio, 3),
                "saturated_suspect": len(members) >= 4 and busy_ratio >= 0.8,
            }
        )
    result.sort(key=lambda item: (item["busy_ratio"], item["size"]), reverse=True)
    return result


def top_repeated_stacks(
    threads: list[ThreadInfo], limit: int = 10, depth: int = 8
) -> list[dict]:
    """Stacks idênticas (primeiros ``depth`` frames) compartilhadas por 2+ threads."""
    groups: dict[tuple[str, ...], list[ThreadInfo]] = defaultdict(list)
    for thread in threads:
        if thread.stack:
            groups[thread.stack_signature(depth)].append(thread)

    result = []
    for signature, members in groups.items():
        if len(members) < 2:
            continue
        result.append(
            {
                "count": len(members),
                "threads": [thread.name for thread in members],
                "states": dict(sorted(Counter(t.state for t in members).items())),
                "stack": list(signature),
            }
        )
    result.sort(key=lambda item: item["count"], reverse=True)
    return result[:limit]


def analyze_thread_dump(threads: list[ThreadInfo], top: int = 10) -> dict:
    states = Counter(thread.state for thread in threads)
    return {
        "thread_count": len(threads),
        "states": dict(sorted(states.items())),
        "deadlocks": find_deadlocks(threads),
        "blocked_groups": blocked_groups(threads),
        "pools": analyze_pools(threads),
        "repeated_stacks": top_repeated_stacks(threads, limit=top),
    }


def compare_thread_dumps(
    before: list[ThreadInfo], after: list[ThreadInfo], depth: int = 8
) -> dict:
    """Compara dois dumps casando threads pelo nome.

    Thread presente nos dois, com a mesma assinatura de stack e estado
    RUNNABLE/BLOCKED nos dois, é suspeita de travamento (presa no mesmo
    ponto). Mesma stack em WAITING/TIMED_WAITING tende a ser thread idle
    de pool e é reportada separadamente.

    Limite: pools reutilizam nomes; duas threads diferentes podem ocupar o
    mesmo nome entre dumps. Casar também pelo ``nid`` reduz o ruído quando
    disponível — aqui o nome é a chave e o limite fica declarado.
    """
    before_by_name = {thread.name: thread for thread in before}
    after_by_name = {thread.name: thread for thread in after}

    stuck: list[dict] = []
    unchanged_waiting: list[dict] = []
    state_changes: list[dict] = []
    unchanged = 0

    for name in sorted(before_by_name.keys() & after_by_name.keys()):
        old, new = before_by_name[name], after_by_name[name]
        same_stack = (
            bool(old.stack)
            and old.stack_signature(depth) == new.stack_signature(depth)
        )
        if old.state != new.state:
            state_changes.append(
                {"name": name, "before": old.state, "after": new.state}
            )
        if not same_stack:
            continue
        unchanged += 1
        entry = {
            "name": name,
            "state_before": old.state,
            "state_after": new.state,
            "top_frame": new.top_frame,
            "stack": list(new.stack_signature(depth)),
        }
        if old.state in BUSY_STATES and new.state in BUSY_STATES:
            stuck.append(entry)
        elif new.state in {"WAITING", "TIMED_WAITING"}:
            unchanged_waiting.append(entry)

    return {
        "before_count": len(before),
        "after_count": len(after),
        "new_threads": sorted(after_by_name.keys() - before_by_name.keys()),
        "disappeared_threads": sorted(before_by_name.keys() - after_by_name.keys()),
        "unchanged_stack_count": unchanged,
        "stuck_suspects": stuck,
        "unchanged_waiting": unchanged_waiting,
        "state_changes": state_changes,
    }
