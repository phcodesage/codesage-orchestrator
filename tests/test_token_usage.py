import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "token_usage.py"
sys.path.insert(0, str(ROOT / "scripts"))

from token_usage import role_of  # noqa: E402

SESSION = "0000aaaa-root"


def rollout(thread_id, source, model, effort, usages, limits=None, day="2026/09/10", session=SESSION):
    lines = [
        {
            "type": "session_meta",
            "timestamp": "2026-09-10T08:00:00Z",
            "payload": {
                "id": thread_id,
                "session_id": session,
                "source": source,
                "timestamp": "2026-09-10T08:00:00Z",
                "cwd": "/work/app",
                "cli_version": "0.154.0",
            },
        },
        {"type": "turn_context", "timestamp": "2026-09-10T08:00:01Z", "payload": {"model": model, "effort": effort}},
        {"type": "response_item", "payload": {"type": "message", "content": "x" * 5000}},
    ]
    for i, usage in enumerate(usages):
        lines.append(
            {"type": "token_usage_record", "timestamp": f"2026-09-10T08:0{i + 1}:00Z", "payload": {"usage": usage}}
        )
    if limits:
        for stamp, used in limits:
            lines.append(
                {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {"plan_type": "plus", "primary": {"used_percent": used}, "secondary": {"used_percent": used / 10}},
                    },
                }
            )
    return day, f"rollout-{thread_id}.jsonl", "\n".join(json.dumps(line) for line in lines) + "\n"


def usage(inp, cached, out):
    return {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out, "reasoning_output_tokens": 1, "total_tokens": inp + out}


class RoleTests(unittest.TestCase):
    def test_role_shapes(self):
        self.assertEqual(role_of({"id": "a", "session_id": "a", "source": "cli"}), ("root", ""))
        self.assertEqual(role_of({"source": {"subagent": "review"}}), ("review", ""))
        self.assertEqual(
            role_of({"source": {"subagent": {"thread_spawn": {"agent_role": "builder", "agent_nickname": "Nova"}}}}),
            ("builder", "Nova"),
        )
        self.assertEqual(role_of({"source": {"subagent": {"other": "guardian"}}}), ("guardian", ""))
        self.assertEqual(role_of({"id": "b", "session_id": "a", "thread_source": "guardian_review"}), ("guardian_review", ""))


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.sessions = Path(cls._tmp.name)
        spawn = lambda role: {"subagent": {"thread_spawn": {"agent_role": role}}}  # noqa: E731
        files = [
            rollout(SESSION, "cli", "gpt-6-astra", "medium", [usage(1000, 900, 50), usage(2000, 1900, 70)],
                    limits=[("2026-09-10T08:01:00Z", 10), ("2026-09-10T08:30:00Z", 25)]),
            rollout("0000aaab-scout", spawn("scout"), "gpt-5.6-luna", "max", [usage(500, 400, 30)]),
            rollout("0000aaac-guard", {"subagent": {"other": "guardian"}}, "gpt-6-astra", "low", [usage(99, 0, 1)]),
            # A solo session on another day.
            # A cheaper run of the same task: Luna root, two scouts.
            rollout("1111bbbb-root", "cli", "gpt-5.6-luna", "max", [usage(1000, 950, 40)], session="1111bbbb-root",
                    limits=[("2026-09-10T08:01:00Z", 30), ("2026-09-10T08:10:00Z", 34)], day="2026/09/09"),
            rollout("1111bbbc-scout", spawn("scout"), "gpt-5.6-luna", "low", [usage(300, 200, 10)],
                    session="1111bbbb-root", day="2026/09/09"),
            rollout("1111bbbd-scout", spawn("scout"), "gpt-5.6-luna", "low", [usage(300, 200, 10)],
                    session="1111bbbb-root", day="2026/09/09"),
            ("2026/09/11", "rollout-solo.jsonl", json.dumps({"type": "session_meta", "payload": {"id": "solo", "session_id": "solo", "source": "cli", "timestamp": "2026-09-11T00:00:00Z"}}) + "\n"),
        ]
        for day, name, body in files:
            folder = cls.sessions / day
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(body, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def cli(self, *args, code=0):
        # Point CODEX_HOME at the fixture so a real price file on this machine is never picked up.
        env = dict(os.environ, CODEX_HOME=str(self.sessions / "no-codex-home"))
        env.pop("CODESAGE_PRICES", None)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--sessions-dir", str(self.sessions), *args],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout if code == 0 else result.stderr

    def prices(self, models):
        path = self.sessions / "prices.json"
        path.write_text(json.dumps({"currency": "USD", "per": 1000, "models": models}), encoding="utf-8")
        return str(path)

    def test_sessions_lists_only_orchestrated_by_default(self):
        out = self.cli("sessions")
        self.assertRegex(out, r"0000aaaa\s+1\s+/work/app")
        self.assertNotIn("solo", out)
        self.assertIn("solo", self.cli("sessions", "--all"))

    def test_date_filter(self):
        self.assertIn("no sessions with subagents", self.cli("sessions", "--date", "2026-09-11"))

    def test_markdown_report_totals_exclude_auto_review(self):
        out = self.cli("report", "0000")
        self.assertIn("threads: 3 (2 counted)", out)
        self.assertIn("| root | gpt-6-astra / medium | 2 | 200 | 2,800 | 120 |", out)
        self.assertIn("| scout | gpt-5.6-luna / max | 1 | 100 | 400 | 30 |", out)
        self.assertIn("| **all** | 2 | 3 | 300 | 3,200 | 150 |", out)
        self.assertIn("5h 10% -> 25%", out)
        self.assertIn("Excluded 1 Codex auto-review", out)

    def test_include_auto_review(self):
        self.assertIn("| **all** | 3 | 4 | 399 |", self.cli("report", "0000", "--include-auto-review"))

    def test_csv_and_json(self):
        table = list(csv.DictReader(io.StringIO(self.cli("report", "0000", "--format", "csv"))))
        self.assertEqual([row["role"] for row in table], ["root", "scout"])
        self.assertEqual(sum(int(row["output_tokens"]) for row in table), 150)

        report = json.loads(self.cli("report", SESSION, "--format", "json"))
        self.assertEqual(report["session_id"], SESSION)
        self.assertEqual(len(report["threads"]), 3)
        self.assertEqual(table[0]["est_cost"], "")
        self.assertNotIn("est_cost", report["threads"][0])

    def test_costs_from_price_file(self):
        # Per 1,000 tokens: root uncached 200 * 2 + cached 2,800 * 0.5 + output 120 * 10 = 3.0
        prices = self.prices({
            "gpt-6-astra": {"input": 2, "cached_input": 0.5, "output": 10},
            "gpt-5.6-luna": {"input": 1, "output": 4},  # cached_input defaults to input
        })
        out = self.cli("--prices", prices, "report", "0000")
        self.assertIn("| root | gpt-6-astra / medium | 2 | 200 | 2,800 | 120 | 2 | 30m00s | $3.00 |", out)
        # Scout: (100 + 400) * 1 + 30 * 4 = 620 / 1000 = 0.62
        self.assertIn("| gpt-5.6-luna | 1 | 1 | 100 | 400 | 30 | 1 | $0.6200 |", out)
        self.assertIn("| $3.62 |", out)
        table = list(csv.DictReader(io.StringIO(self.cli("--prices", prices, "report", "0000", "--format", "csv"))))
        self.assertEqual([row["est_cost"] for row in table], ["3.000000", "0.620000"])
        report = json.loads(self.cli("--prices", prices, "report", "0000", "--format", "json"))
        self.assertEqual(report["threads"][0]["est_cost"], {"gpt-6-astra": 3.0})

    def test_missing_model_price_is_flagged_not_zero(self):
        out = self.cli("--prices", self.prices({"gpt-6-astra": {"input": 2, "output": 10}}), "report", "0000")
        self.assertIn("| gpt-5.6-luna | 1 | 1 | 100 | 400 | 30 | 1 | ? |", out)
        self.assertIn("No price for: gpt-5.6-luna", out)
        self.assertIn("| ≥ $", out)

    def test_family_price_covers_dated_variant(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from token_usage import price_for
        prices = {"models": {"gpt-6-astra": {"input": 1, "cached_input": 1, "output": 1}}}
        self.assertIsNotNone(price_for(prices, "gpt-6-astra-2026-10-01"))
        self.assertIsNone(price_for(prices, "gpt-6-astral"))

    def test_bad_price_file_is_an_error(self):
        bad = self.sessions / "bad.json"
        bad.write_text('{"models": {"x": {"input": "cheap"}}}', encoding="utf-8")
        self.assertIn("needs numeric input and output", self.cli("--prices", str(bad), "report", code=1))
        self.assertIn("price file not found", self.cli("--prices", str(self.sessions / "nope.json"), "report", code=1))

    def test_compare_two_sessions(self):
        out = self.cli("compare", "0000", "1111")
        self.assertIn("### Compare `0000aaaa` vs `1111bbbb`", out)
        self.assertIn("| Subagents | 1 | 2 | +100% |", out)
        self.assertIn("| Uncached input | 300 | 250 | -17% |", out)
        self.assertIn("| 5h window used | +15.0 pp | +4.0 pp | -11.0 pp |", out)
        self.assertIn("| scout | 1 | 2 | 100 | 200 | 30 | 20 |", out)
        self.assertNotIn("Est. cost", out)
        priced = self.cli("--prices", self.prices({"gpt-6-astra": {"input": 2, "cached_input": 0.5, "output": 10},
                                                   "gpt-5.6-luna": {"input": 1, "output": 4}}), "compare", "0000", "1111")
        self.assertIn("| Est. cost | $3.62 |", priced)

    def test_compare_rejects_same_or_ambiguous_session(self):
        self.assertIn("same session", self.cli("compare", "0000", "0000aa", code=2))
        self.assertIn("matched 0 sessions", self.cli("compare", "0000", "9999", code=2))


if __name__ == "__main__":
    unittest.main()
