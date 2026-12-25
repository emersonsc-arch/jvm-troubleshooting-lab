"""CLI do JVM Troubleshooting Lab.

Uso:
    python -m jvm_lab threaddump <arquivo> [--format markdown|json]
    python -m jvm_lab gclog <arquivo> [--long-pause-ms 200]
    python -m jvm_lab compare <antes> <depois>

Códigos de saída: 0 = ok; 1 = achado com --fail-on-deadlock/--fail-on-full-gc;
2 = erro de leitura/parse (arquivo sem threads/eventos reconhecíveis).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .gclog import analyze_gc_log, parse_gc_log
from .report import (
    compare_next_steps,
    gc_next_steps,
    render_compare_markdown,
    render_gc_markdown,
    render_thread_dump_markdown,
    thread_dump_next_steps,
    to_json,
)
from .threaddump import analyze_thread_dump, compare_thread_dumps, parse_thread_dump


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def _emit(text: str, output: Optional[str]) -> None:
    if output:
        Path(output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _cmd_threaddump(args: argparse.Namespace) -> int:
    threads = parse_thread_dump(_read(args.file))
    if not threads:
        print(f"erro: nenhuma thread reconhecida em {args.file}", file=sys.stderr)
        return 2
    analysis = analyze_thread_dump(threads, top=args.top)
    if args.format == "json":
        payload = {
            "source": args.file,
            "analysis": analysis,
            "next_steps": thread_dump_next_steps(analysis),
        }
        _emit(to_json(payload), args.output)
    else:
        _emit(render_thread_dump_markdown(args.file, analysis), args.output)
    if args.fail_on_deadlock and analysis["deadlocks"]:
        return 1
    return 0


def _cmd_gclog(args: argparse.Namespace) -> int:
    events = parse_gc_log(_read(args.file))
    if not events:
        print(f"erro: nenhum evento de GC reconhecido em {args.file}", file=sys.stderr)
        return 2
    analysis = analyze_gc_log(events, long_pause_ms=args.long_pause_ms)
    if args.format == "json":
        payload = {
            "source": args.file,
            "analysis": analysis,
            "next_steps": gc_next_steps(analysis),
        }
        _emit(to_json(payload), args.output)
    else:
        _emit(render_gc_markdown(args.file, analysis), args.output)
    if args.fail_on_full_gc and analysis["full_gc_count"]:
        return 1
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    before = parse_thread_dump(_read(args.before))
    after = parse_thread_dump(_read(args.after))
    if not before or not after:
        print("erro: um dos dumps não tem threads reconhecíveis", file=sys.stderr)
        return 2
    analysis = compare_thread_dumps(before, after)
    if args.format == "json":
        payload = {
            "before": args.before,
            "after": args.after,
            "analysis": analysis,
            "next_steps": compare_next_steps(analysis),
        }
        _emit(to_json(payload), args.output)
    else:
        _emit(render_compare_markdown(args.before, args.after, analysis), args.output)
    if args.fail_on_stuck and analysis["stuck_suspects"]:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jvm_lab",
        description="Analisador de thread dumps e GC logs da JVM (stdlib apenas).",
    )
    parser.add_argument("--version", action="version", version=f"jvm_lab {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--format", choices=["markdown", "json"], default="markdown",
            help="formato do relatório (padrão: markdown)",
        )
        sub.add_argument("--output", help="arquivo de saída (padrão: stdout)")

    td = subparsers.add_parser("threaddump", help="analisa um thread dump (jstack)")
    td.add_argument("file")
    td.add_argument("--top", type=int, default=10, help="máx. de stacks repetidas")
    td.add_argument(
        "--fail-on-deadlock", action="store_true",
        help="sai com código 1 se houver deadlock (útil em CI)",
    )
    common(td)
    td.set_defaults(func=_cmd_threaddump)

    gc = subparsers.add_parser("gclog", help="analisa um GC log")
    gc.add_argument("file")
    gc.add_argument(
        "--long-pause-ms", type=float, default=200.0,
        help="limiar de pausa longa em ms (padrão: 200)",
    )
    gc.add_argument(
        "--fail-on-full-gc", action="store_true",
        help="sai com código 1 se houver Full GC (útil em CI)",
    )
    common(gc)
    gc.set_defaults(func=_cmd_gclog)

    cmp_parser = subparsers.add_parser(
        "compare", help="compara dois thread dumps (threads presas)"
    )
    cmp_parser.add_argument("before")
    cmp_parser.add_argument("after")
    cmp_parser.add_argument(
        "--fail-on-stuck", action="store_true",
        help="sai com código 1 se houver suspeita de travamento",
    )
    common(cmp_parser)
    cmp_parser.set_defaults(func=_cmd_compare)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except FileNotFoundError as exc:
        print(f"erro: arquivo não encontrado: {exc.filename}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"erro de leitura/escrita: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
