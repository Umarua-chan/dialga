import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector as USAGE


def build_tiers(cache):
    groups = {}
    for session, project, event, dimensions in USAGE._iter_codex_tier_usage(cache):
        if paths := USAGE._git_paths(project):
            project = paths[0]
        group = groups.setdefault((session, project, *dimensions), {"tokens": 0})
        group["tokens"] += event[6] + event[8]
    return USAGE._codex_tier_rows(groups, ("session", "project"))


class DialgaAttributionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patches = patch.multiple(USAGE, HOME=str(self.root), _LEDGER_FILE=str(self.root / "ledger.json"),
                                 _LEDGER_CACHE={"data": None, "dirty": False})
        patches.start()
        self.addCleanup(patches.stop)
        sessions = self.root / "sessions"
        sessions.mkdir()
        self.file = sessions / "rollout-main.jsonl"
        for key, path in (("CODEX_DIR", sessions), ("CODEX_ARCHIVED_DIR", self.root / "archive"),
                          ("_SCAN_CACHE_FILE", self.root / "scan.json")):
            replacement = patch.object(USAGE, key, str(path))
            replacement.start()
            self.addCleanup(replacement.stop)
        self.cache = {"v": USAGE._SCAN_CACHE_VERSION}
        self.write("session_meta", {"id": "s", "cwd": "/work/one"})

    def write(self, kind, payload, timestamp="2026-11-20T12:00:00Z"):
        with self.file.open("a") as f:
            record = {"timestamp": timestamp, "type": kind, "payload": payload}
            f.write(json.dumps(record, separators=(",", ":")) + "\n")

    def scan(self):
        USAGE.scan_codex(self.cache)
        return {(r["effort"], r["requested"], r["actual"]): r["tokens"]
                for r in build_tiers(self.cache)}

    def test_same_session_switch_across_append_and_response_mirrors(self):
        def settings(tier, owner="s"):
            self.write("event_msg", {"type": "thread_settings_applied", "thread_id": owner,
                                     "thread_settings": {"service_tier": tier}})

        def turn(tid, effort):
            self.write("event_msg", {"type": "task_started", "turn_id": tid})
            self.write("turn_context", {"turn_id": tid, "effort": effort, "model": "gpt-5.5"})

        def usage(inp, out):
            return {"input_tokens": inp, "cached_input_tokens": inp // 2, "output_tokens": out,
                    "reasoning_output_tokens": out // 2}

        def response(tid, seen, total, **fields):
            self.write("token_usage_record", {"turn_id": tid, "thread_id": "s", "response_id": tid,
                       "usage": seen, "thread_token_usage": total, **fields})

        def legacy(seen, total):
            self.write("event_msg", {"type": "token_count", "info": {
                "last_token_usage": seen, "total_token_usage": total}})

        settings("default")
        turn("a", "low")
        response("a", usage(100, 20), usage(100, 20))
        legacy(usage(100, 20), usage(100, 20))
        self.assertEqual(self.scan(), {("low", "default", "unknown"): 120})
        settings("priority")
        turn("b", "high")
        settings("default", owner="other-thread")
        legacy(usage(200, 40), usage(300, 60))
        self.assertEqual(self.scan()[("high", "priority", "unknown")], 240)
        response("b", usage(200, 40), usage(300, 60), response={"service_tier": "default"})
        settings(None)
        turn("c", None)
        response("c", usage(10, 2), usage(310, 62))
        self.assertEqual(self.scan(), {("low", "default", "unknown"): 120,
                         ("high", "priority", "default"): 240, ("unknown", "unknown", "unknown"): 12})

    def test_codex_reports_group_qualified_and_bare_model_ids(self):
        rows = USAGE._codex_tier_rows({("openai/gpt-6.2-sol", "high", "default", "unknown"): {"tokens": 10},
                                      ("gpt-6.2-sol", "high", "default", "unknown"): {"tokens": 20}})
        self.assertEqual(rows, [{"model": "gpt-6.2-sol", "effort": "high", "requested": "default",
                                 "actual": "unknown", "tokens": 30}])

    def test_late_usage_keeps_the_completed_turn_settings(self):
        for turn, tier in (("before", "default"), ("after", "priority")):
            self.write("event_msg", {"type": "thread_settings_applied", "thread_id": "s",
                                     "thread_settings": {"service_tier": tier}})
            self.write("event_msg", {"type": "task_started", "turn_id": turn})
            self.write("turn_context", {"model": "gpt-5.5", "turn_id": turn, "effort": "high"})
            self.write("event_msg", {"type": "task_complete", "turn_id": turn})
        for turn, amount in (("before", 100), ("after", 200)):
            self.write("token_usage_record", {"thread_id": "s", "turn_id": turn, "response_id": turn,
                       "usage": {"input_tokens": amount}})
        self.assertEqual(self.scan(), {("high", "default", "unknown"): 100,
                                       ("high", "priority", "unknown"): 200})

    def test_turn_latency_follows_first_accounted_response_once(self):
        for model in ("first", "second"):
            self.write("token_usage_record", {"turn_id": "a", "response_id": model, "model": model,
                                              "usage": {"input_tokens": 100, "output_tokens": 10}})
        self.scan()
        for _ in range(2):
            self.write("event_msg", {"type": "task_complete", "turn_id": "a", "time_to_first_token_ms": 760})
        self.scan()
        rows, _ = USAGE.build_activity(self.cache)
        self.assertEqual({r["model"]: r.get("ttft_ms") for r in rows if r["session"] == "s"},
                         {"first": [760], "second": None})

    def test_compaction_usage_before_its_turn_context_backfills_only_matching_turn(self):
        def usage(turn, tokens):
            self.write("event_msg", {"type": "task_started", "turn_id": turn})
            self.write("token_usage_record", {"thread_id": "s", "turn_id": turn,
                       "response_id": turn, "usage": {"input_tokens": tokens}})

        usage("missing", 5)
        usage("compaction", 245028)
        self.assertEqual(self.scan(), {("unknown", "unknown", "unknown"): 245033})
        self.write("turn_context", {"turn_id": "compaction", "model": "gpt-6.2-sol",
                                   "effort": "high", "service_tier": "priority"})
        expected = {("high", "priority", "unknown"): 245028, ("unknown", "unknown", "unknown"): 5}
        self.assertEqual(self.scan(), expected)
        self.cache = {"v": USAGE._SCAN_CACHE_VERSION}
        self.assertEqual(self.scan(), expected)

    def test_overlapping_segments_keep_returned_tier_and_count_once(self):
        event = ["2026-11-20T12:00:00Z", "2026-11-20", 100, 0, 10, 0, 100, 0, 10, 0, 0,
                 "gpt-5.5", None, None, None, "turn", "high", "priority", None]
        response = event.copy()
        response[12], response[18] = "response", "default"
        cache = {}
        for path, row in (("a", event), ("b", response)):
            USAGE._codex_write_event_cache(path, [row])
            cache[path] = {"session_id": "s", "canonical": True, "event_count": 1}
        USAGE._codex_link_segment_mirrors(cache)
        output, = build_tiers({"codex": cache})
        self.assertEqual((output["requested"], output["actual"], output["tokens"]),
                         ("priority", "default", 110))

    def test_feedback_matches_thread_and_turn_ignoring_feature_flag(self):
        db = sqlite3.connect(self.root / "logs_2.sqlite")
        try:
            db.execute("create table logs(thread_id, feedback_log_body, target)")
            for thread, turn, tier in (("s", "a", "default"), ("s", "b", "priority"),
                                       ("s", "b", "default"), ("other", "a", "priority")):
                body = f'turn_id={turn} model=some: tags_json=' + json.dumps(
                    {"feature.fast_mode": "true", "service_tier": tier})
                db.execute("insert into logs values (?, ?, 'feedback_tags')", (thread, body))
            db.commit()
        finally:
            db.close()
        self.assertEqual(USAGE._codex_feedback_tiers(), {("s", "a"): "default", ("other", "a"): "priority"})
