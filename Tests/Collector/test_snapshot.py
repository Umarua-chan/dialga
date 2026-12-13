import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


class DialgaSnapshotTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git"), "Git worktree discovery")
    def test_worktrees_share_project_without_merging_same_named_repos(self):
        script = Path(__file__).resolve().parents[2] / "collector.py"
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            env = {"HOME": str(home), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1"}
            main, linked, other = home / "repo", home / "cod workspace", home / "other/repo"

            def git(*args):
                subprocess.run(["git", *args], env=env, check=True, capture_output=True, timeout=10)

            git("init", main)
            git("-C", main, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-m", "fixture")
            git("-C", main, "worktree", "add", "--detach", linked)
            git("init", other)
            (linked / "subdir").mkdir()
            logs = home / ".codex/sessions"
            logs.mkdir(parents=True)
            now = datetime.now(timezone.utc).isoformat()
            for sid, cwd, tokens in [("a", main, 100), ("b", linked / "subdir", 80),
                                     ("c", other, 50), ("d", home, 20)]:
                events = [("session_meta", {"id": sid, "cwd": str(cwd)}),
                          ("token_usage_record", {"response_id": sid, "model": "m-" + sid,
                                                  "usage": {"input_tokens": tokens}})]
                (logs / f"rollout-{sid}.jsonl").write_text("".join(
                    json.dumps({"type": kind, "timestamp": now, "payload": payload}) + "\n"
                    for kind, payload in events))

            def check():
                subprocess.run([sys.executable, "-IB", str(script)], env=env,
                               check=True, capture_output=True, timeout=45)
                data = json.loads((home / "Library/Application Support/Dialga/snapshot.json").read_text())
                self.assertEqual({r["path"]: r["tokens"] for r in data["projects"]},
                                 {str(main): 180, str(other): 50, str(home): 20})
                self.assertEqual([row["model"] for row in data["projects"][0]["models"]], ["m-a", "m-b"])
                for key in ("activity", "tiers", "projects"):
                    self.assertEqual(sum(row["tokens"] for row in data[key]), 250)
                b, = (r for r in data["activity"] if r["session"] == "b")
                self.assertEqual((b["project"], b["workspace"], b["cwd"]),
                                 (str(main), str(linked), str(linked / "subdir")))
                self.assertEqual({r["session"] for r in data["tiers"] if r["project"] == str(main)}, {"a", "b"})
            check()
            git("-C", main, "worktree", "remove", linked)
            check()

    def test_archived_copy_and_appended_turn_reconcile_across_reports(self):
        script = Path(__file__).resolve().parents[2] / "collector.py"
        now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
        model = "gpt-5.4"
        project = "/work/atlas"
        session = "cefbc773-3b46-4025-9126-73b0551c36cb"
        limits = {
            "limit_id": "codex",
            "primary": {"window_minutes": 300, "used_percent": 12, "resets_at": int(now.timestamp()) + 3600},
            "secondary": {"window_minutes": 10080, "used_percent": 45, "resets_at": int(now.timestamp()) + 86400},
        }

        def record(offset, kind, payload):
            return json.dumps({"timestamp": (now + timedelta(seconds=offset)).isoformat(),
                               "type": kind, "payload": payload}, separators=(",", ":")) + "\n"

        def turn(offset, number, effort, tier, amount, total):
            turn_id = f"turn-{number}"
            return "".join([
                record(offset, "event_msg", {"type": "thread_settings_applied", "thread_id": session,
                       "thread_settings": {"model": model, "reasoning_effort": effort, "service_tier": tier}}),
                record(offset + 1, "turn_context", {"turn_id": turn_id, "cwd": project, "model": model, "effort": effort}),
                record(offset + 2, "event_msg", {"type": "token_count", "rate_limits": limits, "info": {
                    "last_token_usage": {"input_tokens": amount, "cached_input_tokens": 10,
                                         "output_tokens": 4, "reasoning_output_tokens": 2},
                    "total_token_usage": {"input_tokens": total, "cached_input_tokens": 10 * number,
                                          "output_tokens": 4 * number, "reasoning_output_tokens": 2 * number}}}),
            ])

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            live = home / ".codex" / "sessions" / ("rollout-" + session + ".jsonl")
            archive = home / ".codex" / "archived_sessions" / live.name
            live.parent.mkdir(parents=True)
            archive.parent.mkdir(parents=True)
            first = record(0, "session_meta", {"id": session, "cwd": project, "model_provider": "openai"})
            first += turn(1, 1, "low", "default", 30, 30)
            live.write_text(first)
            archive.write_text(first)
            env = {"HOME": str(home), "PATH": os.defpath}

            def snapshot():
                subprocess.run([sys.executable, "-I", "-B", str(script)],
                               env=env, capture_output=True, check=True, timeout=60)
                path = home / "Library" / "Application Support" / "Dialga" / "snapshot.json"
                return json.loads(path.read_text())

            initial = snapshot()
            self.assertEqual(initial["projects"][0]["tokens"], 34)
            self.assertNotIn("ttft_ms", initial["activity"][0])
            self.assertEqual({w["window"]: w["tokens"] for w in initial["quota_history"]},
                             {"5h": 34, "week": 34})
            with live.open("a") as stream:
                stream.write(record(3, "event_msg", {"type": "task_complete", "turn_id": "turn-1",
                                    "time_to_first_token_ms": 1234, "duration_ms": 2000}))
                stream.write(turn(4, 2, "high", "priority", 70, 100))
                stream.write(record(7, "event_msg", {"type": "task_complete", "turn_id": "turn-2",
                                    "time_to_first_token_ms": 5000, "duration_ms": 3000}))
            final = snapshot()
            self.assertEqual({r["effort"]: r.get("ttft_ms") for r in final["activity"]},
                             {"low": [1234], "high": None})
            self.assertFalse(final["scan_errors"])
            self.assertEqual(len(final["projects"]), 1)
            result = final["projects"][0]
            self.assertEqual((result["path"], result["tokens"]), (project, 108))
            self.assertEqual([m["tokens"] for m in result["models"]], [108])
            buckets = {(r["session"], r["effort"], r["requested"], r["actual"]): r["tokens"]
                       for r in final["tiers"]}
            self.assertEqual(buckets, {(session, "low", "default", "unknown"): 34,
                                       (session, "high", "priority", "unknown"): 74})
            self.assertEqual({w["window"]: (w["tokens"], w["used_percent"]) for w in final["quota"]},
                             {"5h": (108, 12), "week": (108, 45)})
            self.assertEqual({w["window"]: (w["tokens"], w["used_percent"]) for w in final["quota_history"]},
                             {"5h": (108, 12), "week": (108, 45)})
            history = home / "Library" / "Application Support" / "Dialga" / "codex_quota_history.json"
            self.assertEqual(history.stat().st_mode & 0o077, 0)

    def test_codex_only_history_keeps_measured_dimensions_after_source_removal(self):
        script = Path(__file__).resolve().parents[2] / "collector.py"
        start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(minute=0, second=0, microsecond=0)

        def record(second, kind, **fields):
            return json.dumps({"timestamp": (start + timedelta(seconds=second)).isoformat(),
                               "type": kind, "payload": fields}) + "\n"

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            logs = home / ".codex" / "sessions"
            logs.mkdir(parents=True)
            path = logs / "rollout-one.jsonl"
            path.write_text("".join([
                record(0, "session_meta", id="one", cwd="/app"),
                record(1, "event_msg", type="task_started", turn_id="a"),
                record(2, "turn_context", turn_id="a", model="request", service_tier="priority", effort="high"),
                record(3, "event_msg", type="thread_settings_applied",
                       thread_settings={"service_tier": "default"}),
                record(5, "event_msg", type="item_completed", item={"type": "Reasoning"},
                       started_at_ms=int(start.timestamp() + 4) * 1000),
                record(9, "token_usage_record", turn_id="a", response_id="r1", model="returned",
                       actual_service_tier="default", usage={"input_tokens": 200, "cached_input_tokens": 100,
                       "output_tokens": 100, "reasoning_output_tokens": 30}),
                record(10, "token_usage_record", turn_id="a", response_id="r1",
                       usage={"input_tokens": 200, "output_tokens": 100}),
                record(11, "event_msg", type="task_complete", turn_id="a", last_agent_message="x" * 70000,
                       time_to_first_token_ms=3237, duration_ms=10000),
                record(12, "event_msg", type="task_started", turn_id="b"),
                record(13, "turn_context", turn_id="b", model="returned", effort="low"),
                record(22, "token_usage_record", turn_id="b", response_id="r2",
                       usage={"input_tokens": 300, "output_tokens": 50}),
            ]))
            other = home / ".claude" / "projects" / "app"
            other.mkdir(parents=True)
            (other / "session.jsonl").write_text(record(2, "assistant", usage={"input_tokens": 9999}))
            folder = home / "Library/Application Support/Dialga"

            def snapshot():
                subprocess.run([sys.executable, "-IB", str(script)],
                               env={"HOME": temp, "PATH": os.defpath}, capture_output=True, check=True, timeout=45)
                data = json.loads((folder / "snapshot.json").read_text())
                for rows in ("activity", "tiers", "projects"):
                    self.assertEqual(sum(r["tokens"] for r in data[rows]), 650)
                return {r["effort"]: r for r in data["activity"]}

            data = snapshot()
            self.assertEqual(set(json.loads((folder / "ledger.json").read_text())["tools"]),
                             {"codex", "codex_reserve"})
            fast, standard = data["high"], data["low"]
            self.assertEqual((fast["model"], fast["requested"], fast["actual"]), ("returned", "priority", "default"))
            self.assertEqual((fast["read"], fast["cache_input"], fast["reasoning"]), (100, 200, 30))
            self.assertEqual(fast["perf"]["generation"]["g"], 5)
            self.assertEqual(fast["ttft_ms"], [3237])
            self.assertNotIn("ttft_ms", standard)
            self.assertEqual(standard["perf"]["elapsed"]["g"], 10)
            self.assertEqual((standard["cache_input"], standard["cache_samples"], standard["actual"]), (0, 0, "unknown"))
            self.assertEqual(snapshot(), data)
            path.unlink()
            self.assertEqual(snapshot(), data)
            history = folder / "codex_quota_history.json"
            history.write_text("invalid")
            self.assertEqual(snapshot(), data)
            self.assertEqual(history.read_text(), "invalid")
            self.assertEqual(json.loads((folder / "snapshot.json").read_text())["scan_errors"],
                             ["codex_quota_history"])

    def test_interleaved_legacy_snapshots_never_return_as_a_ledger_balance(self):
        script = Path(__file__).resolve().parents[2] / "collector.py"
        start = datetime.now(timezone.utc) - timedelta(minutes=10)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".codex/sessions/rollout-legacy.jsonl"
            path.parent.mkdir(parents=True)
            state = Path(tmp) / "Library/Application Support/Dialga"

            def write(second, total, amount):
                payload = {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": amount},
                    "total_token_usage": {"input_tokens": total}},
                    "rate_limits": {"primary": {"window_minutes": 300, "used_percent": 20,
                                               "resets_at": int(start.timestamp()) + 900}}}
                with path.open("a") as handle:
                    print(json.dumps({"type": "event_msg", "timestamp": (start + timedelta(seconds=second)).isoformat(),
                                      "payload": payload}), file=handle)

            def check():
                subprocess.run([sys.executable, "-IB", str(script)],
                               env={"HOME": tmp, "PATH": os.defpath}, check=True, capture_output=True, timeout=45)
                data = json.loads((state / "snapshot.json").read_text())
                self.assertEqual(sum(r["tokens"] for r in data["activity"]), 60)
                self.assertEqual(data["quota_history"][0]["tokens"], 60)
                self.assertEqual(sum(r["tokens"] for r in data["tiers"]), 60)

            write(1, 10, 10)
            write(2, 30, 20)
            write(3, 60, 30)
            check()
            write(4, 30, 20)
            check()
            path.unlink()
            check()
