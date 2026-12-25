"""Relatórios Markdown/JSON com evidência e próximos passos genéricos.

Os "próximos passos" são orientações genéricas de investigação a partir da
evidência encontrada — não são diagnóstico fechado nem recomendação de
mudança em produção sem validação no ambiente.
"""

from __future__ import annotations

import json


def to_json(payload: dict) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _fmt(value: object) -> str:
    return "—" if value is None else str(value)


def thread_dump_next_steps(analysis: dict) -> list[str]:
    steps: list[str] = []
    if analysis["deadlocks"]:
        steps.append(
            "Deadlock confirmado pelo ciclo de locks: revisar a ordem de "
            "aquisição dos locks envolvidos no código e padronizar uma ordem "
            "única; capturar 2–3 dumps em intervalo curto para confirmar que "
            "as threads não se movem antes de qualquer restart."
        )
    if analysis["blocked_groups"]:
        steps.append(
            "Há contenção em lock: olhar o stack do dono do lock (quem segura) "
            "antes de olhar quem espera — o gargalo costuma estar no trabalho "
            "feito dentro da seção crítica (I/O, chamada remota, query lenta)."
        )
    if any(pool["saturated_suspect"] for pool in analysis["pools"]):
        steps.append(
            "Pool com suspeita de saturação: correlacionar com latência de "
            "dependências (banco, APIs, filas) e com a fila de requisições; "
            "aumentar pool sem achar o gargalo só move a fila de lugar."
        )
    if analysis["repeated_stacks"]:
        steps.append(
            "Stacks repetidas indicam ponto quente comum: comparar com um "
            "segundo dump alguns segundos depois (subcomando compare) para "
            "separar trabalho normal de thread presa."
        )
    if not steps:
        steps.append(
            "Nenhum sinal forte neste dump isolado: capturar dumps em série "
            "durante o sintoma e comparar; um dump único raramente fecha "
            "diagnóstico de lentidão."
        )
    return steps


def gc_next_steps(analysis: dict) -> list[str]:
    steps: list[str] = []
    if analysis["full_gc_count"]:
        steps.append(
            "Full GC presente: verificar a causa registrada no log "
            "(System.gc(), ergonomics, metadata, allocation failure) antes "
            "de mexer em heap; cada causa pede uma correção diferente."
        )
    if analysis["long_pause_count"]:
        steps.append(
            "Pausas acima do limiar: cruzar o horário das pausas longas com "
            "latência da aplicação e com o tamanho do heap vivo pós-GC; "
            "pausa longa com heap vivo pequeno sugere tuning, com heap vivo "
            "grande sugere retenção."
        )
    slope = analysis["heap"].get("after_gc_slope_mb_per_min")
    if slope is not None and slope > 0:
        steps.append(
            "Heap pós-GC com tendência de alta no trecho: observar janela "
            "maior; se a alta for sustentada e o pós-Full-GC também subir, "
            "planejar heap dump em janela controlada para análise de retenção."
        )
    throughput = analysis["throughput_estimate"]
    if throughput is not None and throughput < 0.95:
        steps.append(
            "Throughput estimado abaixo de 95%: a aplicação passa tempo "
            "relevante parada em GC; revisar taxa de alocação, tamanho de "
            "heap/gerações e escolha do coletor para o perfil de pausa aceito."
        )
    if not steps:
        steps.append(
            "Sem sinal forte neste trecho: analisar janela que cubra o "
            "horário do sintoma e comparar com um período saudável."
        )
    return steps


def compare_next_steps(analysis: dict) -> list[str]:
    steps: list[str] = []
    if analysis["stuck_suspects"]:
        steps.append(
            "Threads no mesmo stack RUNNABLE/BLOCKED nos dois dumps: "
            "suspeita de travamento ou loop; capturar um terceiro dump e, "
            "se persistir, investigar o método do topo do stack (loop, "
            "espera de I/O sem timeout, contenção)."
        )
    if analysis["new_threads"] or analysis["disappeared_threads"]:
        steps.append(
            "Threads nascendo/morrendo entre dumps: conferir se é pool "
            "elástico normal ou criação de threads fora de pool (cada thread "
            "nova custa stack e pode indicar vazamento de threads)."
        )
    if not steps:
        steps.append(
            "Nenhuma thread presa entre os dois dumps: aumentar o intervalo "
            "entre capturas ou capturar durante o pico do sintoma."
        )
    return steps


def render_thread_dump_markdown(source: str, analysis: dict) -> str:
    lines: list[str] = [
        f"# Thread dump — {source}",
        "",
        f"- Threads: **{analysis['thread_count']}**",
        "- Estados: "
        + ", ".join(f"{state}={count}" for state, count in analysis["states"].items()),
        f"- Deadlocks: **{len(analysis['deadlocks'])}**",
        "",
    ]
    for index, deadlock in enumerate(analysis["deadlocks"], start=1):
        lines.append(f"## Deadlock {index}")
        lines.append("")
        for entry in deadlock["threads"]:
            lock = entry["waiting_for_lock"]
            lines.append(
                f"- `{entry['name']}` ({entry['state']}) espera lock "
                f"`{lock['address']}` ({_fmt(lock['class_name'])}) detido por "
                f"`{entry['held_by']}` — topo: `{_fmt(entry['top_frame'])}`"
            )
        lines.append("")

    if analysis["blocked_groups"]:
        lines += ["## Contenção: threads esperando o mesmo lock", ""]
        for group in analysis["blocked_groups"]:
            lock = group["lock"]
            lines.append(
                f"- Lock `{lock['address']}` ({_fmt(lock['class_name'])}): "
                f"**{group['waiter_count']}** esperando, dono "
                f"`{_fmt(group['owner'])}` ({_fmt(group['owner_state'])}) — "
                f"topo do dono: `{_fmt(group['owner_top_frame'])}`"
            )
            lines.append(f"  - Esperando: {', '.join(group['waiters'])}")
        lines.append("")

    if analysis["pools"]:
        lines += [
            "## Pools inferidos pelo nome",
            "",
            "| Pool | Tamanho | Ocupadas | % ocupadas | Suspeita de saturação | Estados |",
            "|---|---:|---:|---:|---|---|",
        ]
        for pool in analysis["pools"]:
            states = ", ".join(f"{s}={c}" for s, c in pool["states"].items())
            lines.append(
                f"| {pool['pool']} | {pool['size']} | {pool['busy']} | "
                f"{pool['busy_ratio'] * 100:.0f}% | "
                f"{'sim (heurística)' if pool['saturated_suspect'] else 'não'} | {states} |"
            )
        lines.append("")

    if analysis["repeated_stacks"]:
        lines += ["## Stacks repetidas", ""]
        for item in analysis["repeated_stacks"]:
            states = ", ".join(f"{s}={c}" for s, c in item["states"].items())
            lines.append(f"### {item['count']} threads ({states})")
            lines.append("")
            lines.append("Threads: " + ", ".join(item["threads"]))
            lines.append("")
            lines.append("```")
            lines.extend(f"at {frame}" for frame in item["stack"])
            lines.append("```")
            lines.append("")

    lines += ["## Próximos passos (genéricos)", ""]
    lines.extend(f"- {step}" for step in thread_dump_next_steps(analysis))
    lines.append("")
    return "\n".join(lines)


def render_gc_markdown(source: str, analysis: dict) -> str:
    pause = analysis["pause_ms"]
    heap = analysis["heap"]
    throughput = analysis["throughput_estimate"]
    lines: list[str] = [
        f"# GC log — {source}",
        "",
        f"- Eventos de pausa: **{analysis['event_count']}** "
        f"({', '.join(f'{k}={v}' for k, v in analysis['by_kind'].items())})",
        f"- Full GC: **{analysis['full_gc_count']}** "
        f"(pausa total {analysis['full_gc_total_pause_ms']} ms)",
        f"- Pausas (ms): total={pause['total']}, média={_fmt(pause['avg'])}, "
        f"p50={_fmt(pause['p50'])}, p95={_fmt(pause['p95'])}, máx={_fmt(pause['max'])}",
        f"- Janela analisada: {_fmt(analysis['window_s'])} s; "
        f"frequência: {_fmt(analysis['events_per_minute'])} eventos/min",
        "- Throughput estimado: "
        + (f"**{throughput * 100:.2f}%**" if throughput is not None else "não estimado")
        + f" — {analysis['throughput_note']}",
        f"- Heap: antes do 1º GC={_fmt(heap['first_before_mb'])} MB, "
        f"pós-GC inicial={_fmt(heap['first_after_mb'])} MB, "
        f"pós-GC final={_fmt(heap['last_after_mb'])} MB, "
        f"máx. antes={_fmt(heap['max_before_mb'])} MB, "
        f"capacidade={_fmt(heap['capacity_mb'])} MB",
        f"- Tendência do heap pós-GC: {_fmt(heap['after_gc_slope_mb_per_min'])} MB/min "
        "(observação, não diagnóstico de leak)",
        f"- Pausas >= {analysis['long_pause_threshold_ms']} ms: "
        f"**{analysis['long_pause_count']}**",
        "",
        "## Pausas mais longas",
        "",
        "| GC | t (s) | Tipo | Causa | Heap antes→depois (MB) | Pausa (ms) |",
        "|---:|---:|---|---|---|---:|",
    ]
    for event in analysis["longest_pauses"]:
        lines.append(
            f"| {_fmt(event['gc_id'])} | {_fmt(event['timestamp_s'])} | "
            f"{event['kind']} | {_fmt(event['cause'])} | "
            f"{_fmt(event['heap_before_mb'])}→{_fmt(event['heap_after_mb'])} | "
            f"{event['pause_ms']} |"
        )
    lines += ["", "## Próximos passos (genéricos)", ""]
    lines.extend(f"- {step}" for step in gc_next_steps(analysis))
    lines.append("")
    return "\n".join(lines)


def render_compare_markdown(before: str, after: str, analysis: dict) -> str:
    lines: list[str] = [
        f"# Comparação de thread dumps — {before} → {after}",
        "",
        f"- Threads: {analysis['before_count']} → {analysis['after_count']}",
        f"- Suspeitas de travamento (mesmo stack ocupado): "
        f"**{len(analysis['stuck_suspects'])}**",
        f"- Inalteradas em espera (provável idle de pool): "
        f"{len(analysis['unchanged_waiting'])}",
        f"- Novas: {len(analysis['new_threads'])}; "
        f"desaparecidas: {len(analysis['disappeared_threads'])}",
        "",
    ]
    if analysis["stuck_suspects"]:
        lines += ["## Suspeitas de travamento", ""]
        for entry in analysis["stuck_suspects"]:
            lines.append(
                f"### `{entry['name']}` ({entry['state_before']} → {entry['state_after']})"
            )
            lines.append("")
            lines.append("```")
            lines.extend(f"at {frame}" for frame in entry["stack"])
            lines.append("```")
            lines.append("")
    if analysis["new_threads"]:
        lines += ["## Threads novas", "", ", ".join(analysis["new_threads"]), ""]
    if analysis["disappeared_threads"]:
        lines += [
            "## Threads desaparecidas",
            "",
            ", ".join(analysis["disappeared_threads"]),
            "",
        ]
    if analysis["state_changes"]:
        lines += ["## Mudanças de estado", ""]
        lines.extend(
            f"- `{change['name']}`: {change['before']} → {change['after']}"
            for change in analysis["state_changes"]
        )
        lines.append("")
    lines += ["## Próximos passos (genéricos)", ""]
    lines.extend(f"- {step}" for step in compare_next_steps(analysis))
    lines.append("")
    return "\n".join(lines)
