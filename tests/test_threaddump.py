"""Testes do parser/análise de thread dumps (amostras sintéticas inline)."""

import unittest
from pathlib import Path

from jvm_lab.threaddump import (
    analyze_pools,
    analyze_thread_dump,
    blocked_groups,
    compare_thread_dumps,
    find_deadlocks,
    infer_pool_name,
    parse_thread_dump,
    top_repeated_stacks,
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def thread_block(name, state, frames, lock_lines=(), ownable=()):
    lines = [f'"{name}" #1 prio=5 tid=0x0000000000001000 nid=0x1001 runnable']
    if state:
        lines.append(f"   java.lang.Thread.State: {state}")
    for frame in frames:
        lines.append(f"        at {frame}")
    lines.extend(f"        - {line}" for line in lock_lines)
    lines.append("")
    lines.append("   Locked ownable synchronizers:")
    if ownable:
        lines.extend(f"        - <{addr}> (a {cls})" for addr, cls in ownable)
    else:
        lines.append("        - None")
    lines.append("")
    return "\n".join(lines)


class ParseTest(unittest.TestCase):
    def test_parse_example_states_and_locks(self):
        threads = parse_thread_dump(
            (EXAMPLES / "thread-dump-deadlock.txt").read_text(encoding="utf-8")
        )
        self.assertEqual(len(threads), 13)
        by_name = {t.name: t for t in threads}
        self.assertEqual(by_name["main"].state, "WAITING")
        self.assertEqual(by_name["main"].state_detail, "parking")
        self.assertEqual(by_name["VM Thread"].state, "UNKNOWN")
        self.assertEqual(
            by_name["order-service-1"].waiting_to_lock.address, "0x00000000c00000b2"
        )
        self.assertEqual(
            by_name["order-service-1"].locks_held[0].class_name,
            "com.exemplo.loja.Pedido",
        )
        self.assertIsNotNone(by_name["main"].parking_for)
        self.assertIsNotNone(by_name["main"].tid)

    def test_empty_and_garbage(self):
        self.assertEqual(parse_thread_dump(""), [])
        self.assertEqual(parse_thread_dump("linha qualquer\noutra\n"), [])

    def test_waiting_on_parsed(self):
        text = thread_block(
            "consumidor",
            "WAITING (on object monitor)",
            ["com.exemplo.Fila.consumir(Fila.java:10)"],
            ["waiting on <0x00000000000000aa> (a com.exemplo.Fila)"],
        )
        (thread,) = parse_thread_dump(text)
        self.assertEqual(thread.waiting_on.address, "0x00000000000000aa")


class DeadlockTest(unittest.TestCase):
    def test_monitor_deadlock_cycle(self):
        threads = parse_thread_dump(
            (EXAMPLES / "thread-dump-deadlock.txt").read_text(encoding="utf-8")
        )
        deadlocks = find_deadlocks(threads)
        self.assertEqual(len(deadlocks), 1)
        names = {entry["name"] for entry in deadlocks[0]["threads"]}
        self.assertEqual(names, {"order-service-1", "order-service-2"})

    def test_reentrant_lock_deadlock_via_ownable_synchronizers(self):
        lock_a, lock_b = "0x00000000000000a1", "0x00000000000000b2"
        sync = "java.util.concurrent.locks.ReentrantLock$NonfairSync"
        text = thread_block(
            "t1", "WAITING (parking)", ["com.exemplo.A.m(A.java:1)"],
            [f"parking to wait for  <{lock_b}> (a {sync})"],
            ownable=[(lock_a, sync)],
        ) + thread_block(
            "t2", "WAITING (parking)", ["com.exemplo.B.m(B.java:1)"],
            [f"parking to wait for  <{lock_a}> (a {sync})"],
            ownable=[(lock_b, sync)],
        )
        deadlocks = find_deadlocks(parse_thread_dump(text))
        self.assertEqual(len(deadlocks), 1)

    def test_waiting_on_is_not_deadlock(self):
        # Object.wait libera o monitor: ciclo aparente não é deadlock.
        text = thread_block(
            "t1", "WAITING (on object monitor)", ["com.exemplo.A.m(A.java:1)"],
            ["waiting on <0x00000000000000b2> (a com.exemplo.B)",
             "locked <0x00000000000000a1> (a com.exemplo.A)"],
        ) + thread_block(
            "t2", "WAITING (on object monitor)", ["com.exemplo.B.m(B.java:1)"],
            ["waiting on <0x00000000000000a1> (a com.exemplo.A)",
             "locked <0x00000000000000b2> (a com.exemplo.B)"],
        )
        self.assertEqual(find_deadlocks(parse_thread_dump(text)), [])

    def test_condition_parking_is_not_deadlock(self):
        cond = "java.util.concurrent.locks.AbstractQueuedSynchronizer$ConditionObject"
        text = thread_block(
            "t1", "WAITING (parking)", ["com.exemplo.A.m(A.java:1)"],
            [f"parking to wait for  <0x00000000000000c1> (a {cond})"],
        )
        self.assertEqual(find_deadlocks(parse_thread_dump(text)), [])

    def test_three_thread_cycle(self):
        def make(name, holds, waits):
            return thread_block(
                name, "BLOCKED (on object monitor)", [f"com.exemplo.{name}.m(X.java:1)"],
                [f"waiting to lock <{waits}> (a com.exemplo.L)",
                 f"locked <{holds}> (a com.exemplo.L)"],
            )
        text = (
            make("t1", "0x0000000000000001", "0x0000000000000002")
            + make("t2", "0x0000000000000002", "0x0000000000000003")
            + make("t3", "0x0000000000000003", "0x0000000000000001")
        )
        deadlocks = find_deadlocks(parse_thread_dump(text))
        self.assertEqual(len(deadlocks), 1)
        self.assertEqual(len(deadlocks[0]["threads"]), 3)


class ContentionAndPoolsTest(unittest.TestCase):
    def setUp(self):
        self.threads = parse_thread_dump(
            (EXAMPLES / "thread-dump-deadlock.txt").read_text(encoding="utf-8")
        )

    def test_blocked_group_with_owner(self):
        groups = blocked_groups(self.threads)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["waiter_count"], 5)
        self.assertEqual(groups[0]["owner"], "http-nio-8080-exec-1")
        self.assertEqual(groups[0]["owner_state"], "RUNNABLE")

    def test_pool_saturation_heuristic(self):
        pools = {p["pool"]: p for p in analyze_pools(self.threads)}
        self.assertTrue(pools["http-nio-8080-exec"]["saturated_suspect"])
        self.assertEqual(pools["http-nio-8080-exec"]["busy_ratio"], 1.0)
        self.assertFalse(pools["worker"]["saturated_suspect"])

    def test_infer_pool_name(self):
        self.assertEqual(infer_pool_name("http-nio-8080-exec-12"), "http-nio-8080-exec")
        self.assertEqual(infer_pool_name("pool-1-thread-3"), "pool-1-thread")
        self.assertEqual(infer_pool_name("main"), "main")

    def test_repeated_stacks(self):
        repeated = top_repeated_stacks(self.threads)
        self.assertEqual(repeated[0]["count"], 5)
        self.assertEqual(repeated[1]["count"], 3)  # worker-1..3 idle

    def test_analyze_summary(self):
        analysis = analyze_thread_dump(self.threads)
        self.assertEqual(analysis["thread_count"], 13)
        self.assertEqual(analysis["states"]["BLOCKED"], 7)
        self.assertEqual(len(analysis["deadlocks"]), 1)


class CompareTest(unittest.TestCase):
    def test_compare_examples(self):
        before = parse_thread_dump(
            (EXAMPLES / "thread-dump-deadlock.txt").read_text(encoding="utf-8")
        )
        after = parse_thread_dump(
            (EXAMPLES / "thread-dump-depois.txt").read_text(encoding="utf-8")
        )
        result = compare_thread_dumps(before, after)
        stuck = {entry["name"] for entry in result["stuck_suspects"]}
        self.assertEqual(
            stuck, {"http-nio-8080-exec-1", "order-service-1", "order-service-2"}
        )
        self.assertEqual(result["new_threads"], ["scheduler-1"])
        self.assertEqual(result["disappeared_threads"], ["worker-3"])
        waiting = {entry["name"] for entry in result["unchanged_waiting"]}
        self.assertIn("worker-1", waiting)
        self.assertNotIn("worker-1", stuck)

    def test_moved_thread_not_stuck(self):
        before = parse_thread_dump(
            thread_block("t", "RUNNABLE", ["com.exemplo.A.m(A.java:1)"])
        )
        after = parse_thread_dump(
            thread_block("t", "RUNNABLE", ["com.exemplo.B.m(B.java:2)"])
        )
        self.assertEqual(compare_thread_dumps(before, after)["stuck_suspects"], [])


if __name__ == "__main__":
    unittest.main()
