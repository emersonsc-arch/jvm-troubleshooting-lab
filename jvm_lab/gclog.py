"""Parser e análise de GC logs (formatos comuns, simplificados).

Formatos suportados:

1. Unified Logging (JDK 9+), G1/Parallel/ZGC/Shenandoah, ex.::

       [0.123s][info][gc] GC(0) Pause Young (Normal) (G1 Evacuation Pause) 45M->12M(256M) 12.345ms
       [2026-01-01T10:00:00.000-0300][12.500s][info][gc] GC(9) Pause Full (System.gc()) 200M->180M(256M) 890.123ms

2. Formato clássico pré-JDK 9 (Parallel/CMS), ex.::

       12.345: [GC (Allocation Failure)  65536K->12000K(251392K), 0.0123456 secs]
       [Full GC (Ergonomics)  200000K->180000K(251392K), 0.8901234 secs]

Linhas que não casam com nenhum padrão são ignoradas (o log real tem muito
ruído de outras tags). Se nenhum evento for reconhecido, o chamador deve
tratar como erro de parse — nunca inventamos eventos.

Throughput é uma **estimativa declarada**: ``1 - pausa_total / janela``,
onde a janela é o intervalo entre o primeiro e o último evento com
timestamp de uptime. Sem timestamp, não há estimativa.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional

# [0.123s][info][gc] GC(0) Pause Young (Normal) (G1 Evacuation Pause) 45M->12M(256M) 12.345ms
# O prefixo de data/hora opcional vem antes do uptime e é ignorado aqui.
_UNIFIED_RE = re.compile(
    r"\[(?P<uptime>[\d.]+)s\]\[[^\]]*\]\[gc[^\]]*\]\s+"
    r"GC\((?P<id>\d+)\)\s+Pause\s+(?P<kind>Young|Mixed|Full|Initial Mark|Remark|Cleanup)"
    r"(?:\s+\((?P<cause>(?:[^()]|\([^()]*\))*)\))?"
    r"(?:\s+\([^)]*\))?"
    r"\s+(?P<before>[\d.]+)(?P<before_unit>[KMG])->(?P<after>[\d.]+)(?P<after_unit>[KMG])"
    r"\((?P<capacity>[\d.]+)(?P<capacity_unit>[KMG])\)"
    r"\s+(?P<pause>[\d.]+)ms"
)

# Variante unified sem heap na mesma linha (ex.: algumas pausas do ZGC):
# [1.000s][info][gc] GC(3) Pause Mark Start 0.123ms
_UNIFIED_NO_HEAP_RE = re.compile(
    r"\[(?P<uptime>[\d.]+)s\]\[[^\]]*\]\[gc[^\]]*\]\s+"
    r"GC\((?P<id>\d+)\)\s+Pause\s+(?P<kind>[A-Za-z ]+?)\s+(?P<pause>[\d.]+)ms\s*$"
)

# 12.345: [GC (Allocation Failure)  65536K->12000K(251392K), 0.0123456 secs]
# [Full GC (Ergonomics)  200000K->180000K(251392K), 0.8901234 secs]
_CLASSIC_RE = re.compile(
    r"(?:(?P<uptime>[\d.]+):\s*)?"
    r"\[(?P<full>Full\s+)?GC(?:\s+pause)?\s*(?:\((?P<cause>(?:[^()]|\([^()]*\))*)\))?\s*"
    r"(?P<before>[\d.]+)(?P<before_unit>[KMG])->(?P<after>[\d.]+)(?P<after_unit>[KMG])"
    r"\((?P<capacity>[\d.]+)(?P<capacity_unit>[KMG])\)"
    r",\s*(?P<pause_s>[\d.]+)\s+secs\]"
)

_UNIT_TO_MB = {"K": 1.0 / 1024.0, "M": 1.0, "G": 1024.0}


def _to_mb(value: str, unit: str) -> float:
    return round(float(value) * _UNIT_TO_MB[unit], 3)


@dataclass
class GcEvent:
    gc_id: Optional[int]
    timestamp_s: Optional[float]  # uptime da JVM em segundos, quando presente
    kind: str  # Young | Mixed | Full | GC | ...
    cause: Optional[str]
    heap_before_mb: Optional[float]
    heap_after_mb: Optional[float]
    heap_capacity_mb: Optional[float]
    pause_ms: float

    @property
    def is_full(self) -> bool:
        return self.kind == "Full"

    @property
    def reclaimed_mb(self) -> Optional[float]:
        if self.heap_before_mb is None or self.heap_after_mb is None:
            return None
        return round(self.heap_before_mb - self.heap_after_mb, 3)

    def to_dict(self) -> dict:
        return {
            "gc_id": self.gc_id,
            "timestamp_s": self.timestamp_s,
            "kind": self.kind,
            "cause": self.cause,
            "heap_before_mb": self.heap_before_mb,
            "heap_after_mb": self.heap_after_mb,
            "heap_capacity_mb": self.heap_capacity_mb,
            "reclaimed_mb": self.reclaimed_mb,
            "pause_ms": self.pause_ms,
        }


def parse_gc_log(text: str) -> list[GcEvent]:
    """Extrai eventos de pausa de um GC log. Linhas desconhecidas são ignoradas."""
    events: list[GcEvent] = []
    for line in text.splitlines():
        event = _parse_line(line.strip())
        if event is not None:
            events.append(event)
    return events


def _parse_line(line: str) -> Optional[GcEvent]:
    match = _UNIFIED_RE.search(line)
    if match:
        return GcEvent(
            gc_id=int(match.group("id")),
            timestamp_s=float(match.group("uptime")),
            kind=match.group("kind"),
            cause=match.group("cause"),
            heap_before_mb=_to_mb(match.group("before"), match.group("before_unit")),
            heap_after_mb=_to_mb(match.group("after"), match.group("after_unit")),
            heap_capacity_mb=_to_mb(
                match.group("capacity"), match.group("capacity_unit")
            ),
            pause_ms=float(match.group("pause")),
        )

    match = _CLASSIC_RE.search(line)
    if match:
        cause = match.group("cause")
        is_full = bool(match.group("full")) or (cause is not None and "Full" in cause)
        return GcEvent(
            gc_id=None,
            timestamp_s=float(match.group("uptime")) if match.group("uptime") else None,
            kind="Full" if is_full else "GC",
            cause=cause,
            heap_before_mb=_to_mb(match.group("before"), match.group("before_unit")),
            heap_after_mb=_to_mb(match.group("after"), match.group("after_unit")),
            heap_capacity_mb=_to_mb(
                match.group("capacity"), match.group("capacity_unit")
            ),
            pause_ms=round(float(match.group("pause_s")) * 1000.0, 3),
        )

    match = _UNIFIED_NO_HEAP_RE.search(line)
    if match:
        return GcEvent(
            gc_id=int(match.group("id")),
            timestamp_s=float(match.group("uptime")),
            kind=match.group("kind").strip(),
            cause=None,
            heap_before_mb=None,
            heap_after_mb=None,
            heap_capacity_mb=None,
            pause_ms=float(match.group("pause")),
        )
    return None


def percentile(values: list[float], pct: float) -> Optional[float]:
    """Percentil por nearest-rank (simples e reproduzível)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def _heap_after_slope_mb_per_min(events: list[GcEvent]) -> Optional[float]:
    """Inclinação (regressão linear) do heap pós-GC ao longo do tempo.

    Observação, não diagnóstico: heap pós-GC subindo de forma sustentada
    *pode* indicar retenção crescente (leak) ou apenas cache aquecendo.
    """
    points = [
        (event.timestamp_s, event.heap_after_mb)
        for event in events
        if event.timestamp_s is not None and event.heap_after_mb is not None
    ]
    if len(points) < 3:
        return None
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    denominator = sum((p[0] - mean_x) ** 2 for p in points)
    if denominator == 0:
        return None
    slope_per_s = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points) / denominator
    return round(slope_per_s * 60.0, 3)


def analyze_gc_log(events: list[GcEvent], long_pause_ms: float = 200.0) -> dict:
    pauses = [event.pause_ms for event in events]
    kinds = Counter(event.kind for event in events)
    full_events = [event for event in events if event.is_full]
    timestamps = [e.timestamp_s for e in events if e.timestamp_s is not None]
    window_s = (max(timestamps) - min(timestamps)) if len(timestamps) >= 2 else None
    total_pause_ms = round(sum(pauses), 3)

    throughput_estimate: Optional[float] = None
    events_per_minute: Optional[float] = None
    if window_s is not None and window_s > 0:
        throughput_estimate = round(1.0 - (total_pause_ms / 1000.0) / window_s, 4)
        events_per_minute = round(len(events) / (window_s / 60.0), 3)

    with_heap = [e for e in events if e.heap_after_mb is not None]
    heap = {
        "first_before_mb": with_heap[0].heap_before_mb if with_heap else None,
        "first_after_mb": with_heap[0].heap_after_mb if with_heap else None,
        "last_after_mb": with_heap[-1].heap_after_mb if with_heap else None,
        "max_before_mb": max((e.heap_before_mb or 0) for e in with_heap)
        if with_heap
        else None,
        "capacity_mb": with_heap[-1].heap_capacity_mb if with_heap else None,
        "after_gc_slope_mb_per_min": _heap_after_slope_mb_per_min(events),
    }

    longest = sorted(events, key=lambda e: e.pause_ms, reverse=True)[:5]
    long_pauses = [e for e in events if e.pause_ms >= long_pause_ms]

    return {
        "event_count": len(events),
        "by_kind": dict(sorted(kinds.items())),
        "full_gc_count": len(full_events),
        "full_gc_total_pause_ms": round(sum(e.pause_ms for e in full_events), 3),
        "pause_ms": {
            "total": total_pause_ms,
            "avg": round(total_pause_ms / len(pauses), 3) if pauses else None,
            "p50": percentile(pauses, 50),
            "p95": percentile(pauses, 95),
            "max": max(pauses) if pauses else None,
        },
        "window_s": round(window_s, 3) if window_s is not None else None,
        "events_per_minute": events_per_minute,
        "throughput_estimate": throughput_estimate,
        "throughput_note": (
            "Estimativa: 1 - (pausa total / janela entre primeiro e último "
            "evento). Não mede trabalho concorrente do GC nem pausas fora "
            "do trecho analisado."
            if throughput_estimate is not None
            else "Sem timestamps suficientes no log: throughput não estimado."
        ),
        "heap": heap,
        "long_pause_threshold_ms": long_pause_ms,
        "long_pause_count": len(long_pauses),
        "longest_pauses": [event.to_dict() for event in longest],
    }
