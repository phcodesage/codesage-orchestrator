#!/usr/bin/env python3
"""Report Codex token usage for orchestrated sessions.

Codex writes one rollout JSONL file per thread under $CODEX_HOME/sessions
(default ~/.codex/sessions). Subagent threads share the root thread's
`session_id`, so grouping rollouts by it gives the cost of one task,
split by thread, role, and model.

  scripts/token_usage.py sessions [--date YYYY-MM-DD] [--limit N]
  scripts/token_usage.py report [SESSION_ID_PREFIX] [--date YYYY-MM-DD] [--format md|json|csv]
  scripts/token_usage.py compare SESSION_A SESSION_B     # side by side, e.g. plus vs lite on one task

`report` without an id picks the newest session that spawned subagents.
Costs appear when a price file exists: --prices FILE, $CODESAGE_PRICES, or
$CODEX_HOME/codesage-prices.json (see guides/token-usage.md). Without one, no
cost is shown; no prices are built in, because they change.
Read-only and standard library only.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
AUTO_REVIEW_ROLES = {"guardian", "guardian_review"}
EPOCH = datetime.min.replace(tzinfo=timezone.utc)
# Cheap pre-filter: rollouts are dominated by large response items we never need to parse.
INTERESTING = ('"turn_context"', '"token_usage_record"', '"token_count"')


def parse_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def default_sessions_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def rollout_paths(sessions_dir: Path, date: str | None):
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise SystemExit(f"--date must be YYYY-MM-DD, got {date!r}")
        base = sessions_dir / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
        return sorted(base.glob("rollout-*.jsonl")) if base.is_dir() else []
    return sorted(sessions_dir.rglob("rollout-*.jsonl"))


def read_meta(path: Path) -> dict | None:
    try:
        with path.open("r", encoding="utf-8") as fh:
            record = json.loads(fh.readline())
    except (OSError, ValueError):
        return None
    if record.get("type") != "session_meta":
        return None
    return record.get("payload") or {}


def role_of(meta: dict) -> tuple[str, str]:
    """Return (role, nickname) for a thread's session_meta payload."""
    source = meta.get("source")
    if isinstance(source, dict):
        sub = source.get("subagent")
        if isinstance(sub, str):
            return sub, ""
        if isinstance(sub, dict):
            spawn = sub.get("thread_spawn")
            if isinstance(spawn, dict):
                return spawn.get("agent_role") or "subagent", spawn.get("agent_nickname") or ""
            if sub.get("other"):
                return str(sub["other"]), ""
    if meta.get("id") and meta.get("id") == meta.get("session_id"):
        return "root", ""
    return meta.get("thread_source") or "unknown", ""


def group_sessions(sessions_dir: Path, date: str | None) -> dict[str, list[tuple[Path, dict]]]:
    groups: dict[str, list[tuple[Path, dict]]] = defaultdict(list)
    for path in rollout_paths(sessions_dir, date):
        meta = read_meta(path)
        if meta is not None:
            groups[meta.get("session_id") or meta.get("id") or path.stem].append((path, meta))
    return groups


def analyze(path: Path, meta: dict) -> dict:
    role, nickname = role_of(meta)
    usage: dict[str, Counter] = defaultdict(Counter)
    responses: Counter = Counter()
    model = effort = None
    started = ended = parse_time(meta.get("timestamp"))
    cumulative = None
    limits_first = limits_last = None

    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not any(marker in line for marker in INTERESTING):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            stamp = parse_time(record.get("timestamp"))
            if stamp and (ended is None or stamp > ended):
                ended = stamp
            kind = record.get("type")
            payload = record.get("payload") or {}
            if kind == "event_msg":
                kind = payload.get("type")
            if kind == "turn_context":
                model = payload.get("model") or model
                effort = payload.get("effort") or payload.get("reasoning_effort") or effort
            elif kind == "token_usage_record":
                key = model or "unknown"
                for field in FIELDS:
                    usage[key][field] += int((payload.get("usage") or {}).get(field) or 0)
                responses[key] += 1
            elif kind == "token_count":
                info = payload.get("info") or {}
                cumulative = info.get("total_token_usage") or cumulative
                if payload.get("rate_limits"):
                    limits_first = limits_first or payload["rate_limits"]
                    limits_last = payload["rate_limits"]

    if not usage and cumulative:  # older Codex builds without per-response records
        for field in FIELDS:
            usage[model or "unknown"][field] = int(cumulative.get(field) or 0)

    return {
        "id": meta.get("id") or path.stem,
        "parent_thread_id": meta.get("parent_thread_id"),
        "role": role,
        "nickname": nickname,
        "model": model,
        "effort": effort,
        "cwd": meta.get("cwd"),
        "cli_version": meta.get("cli_version"),
        "started": started,
        "ended": ended,
        "usage": {m: dict(c) for m, c in usage.items()},
        "responses": dict(responses),
        "rate_limits_first": limits_first,
        "rate_limits_last": limits_last,
        "counted": role not in AUTO_REVIEW_ROLES,
        "path": str(path),
    }


def subagent_count(session_id: str, items: list[tuple[Path, dict]]) -> int:
    return sum(
        1 for _, meta in items if meta.get("id") != session_id and role_of(meta)[0] not in AUTO_REVIEW_ROLES
    )


def session_start(session_id: str, items: list[tuple[Path, dict]]) -> datetime:
    root = next((m for _, m in items if m.get("id") == session_id), items[0][1])
    return parse_time(root.get("timestamp")) or EPOCH


# --------------------------------------------------------------------------- prices


def default_prices_path() -> Path:
    env = os.environ.get("CODESAGE_PRICES")
    if env:
        return Path(env)
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "codesage-prices.json"


def load_prices(path: Path | None) -> dict | None:
    """Return {"currency", "per", "models": {slug: {input, cached_input, output}}} or None.

    An explicit path must exist; the default location is optional.
    """
    explicit = path is not None
    path = path or default_prices_path()
    if not path.is_file():
        if explicit:
            raise SystemExit(f"price file not found: {path}")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"price file {path} is not valid JSON: {exc}")
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        raise SystemExit(f'price file {path} needs a "models" object: {{"gpt-x": {{"input": 1.0, "cached_input": 0.1, "output": 8.0}}}}')
    per = data.get("per", 1_000_000)
    if not isinstance(per, (int, float)) or per <= 0:
        raise SystemExit(f'price file {path}: "per" must be a positive number of tokens')
    clean = {}
    for slug, rates in models.items():
        if not isinstance(rates, dict):
            continue
        try:
            entry = {key: float(rates[key]) for key in ("input", "output")}
            entry["cached_input"] = float(rates.get("cached_input", rates["input"]))
        except (KeyError, TypeError, ValueError):
            raise SystemExit(f"price file {path}: {slug} needs numeric input and output (cached_input optional)")
        clean[slug] = entry
    return {"currency": str(data.get("currency", "USD")), "per": float(per), "models": clean, "path": str(path)}


def price_for(prices: dict | None, model: str) -> dict | None:
    if not prices:
        return None
    models = prices["models"]
    if model in models:
        return models[model]
    # Allow a family entry such as "gpt-6-astra" to cover dated variants like "gpt-6-astra-2026-10-01".
    prefixes = [slug for slug in models if model.startswith(slug + "-")]
    return models[max(prefixes, key=len)] if prefixes else models.get("*")


def cost_of(usage: dict, rates: dict | None, per: float) -> float | None:
    """Uncached input, cached input, and output at their rates. Reasoning tokens are part of
    output_tokens in Codex usage records, so they are not added again."""
    if rates is None:
        return None
    uncached = usage.get("input_tokens", 0) - usage.get("cached_input_tokens", 0)
    return (
        uncached * rates["input"]
        + usage.get("cached_input_tokens", 0) * rates["cached_input"]
        + usage.get("output_tokens", 0) * rates["output"]
    ) / per


def money(value: float | None, prices: dict | None) -> str:
    if value is None:
        return "?"
    symbol = "$" if prices and prices["currency"] == "USD" else ""
    suffix = "" if symbol else f" {prices['currency'] if prices else ''}".rstrip()
    return f"{symbol}{value:,.4f}{suffix}" if value < 1 else f"{symbol}{value:,.2f}{suffix}"


# --------------------------------------------------------------------------- output


def n(value: int) -> str:
    return f"{value:,}"


def duration(start: datetime | None, end: datetime | None) -> str:
    if not start or not end:
        return "-"
    seconds = max(0, int((end - start).total_seconds()))
    return f"{seconds // 60}m{seconds % 60:02d}s"


def window(limits: dict | None, key: str) -> str:
    part = (limits or {}).get(key) or {}
    return f"{part['used_percent']}%" if "used_percent" in part else "-"


def rows(threads: list[dict], include_auto_review: bool):
    for thread in threads:
        if not (thread["counted"] or include_auto_review):
            continue
        for model, usage in sorted(thread["usage"].items()):
            yield thread, model, usage


def render_md(session_id: str, threads: list[dict], include_auto_review: bool, prices: dict | None = None) -> str:
    root = next((t for t in threads if t["role"] == "root"), threads[0])
    counted = [t for t in threads if t["counted"] or include_auto_review]
    starts = [t["started"] for t in threads if t["started"]]
    ends = [t["ended"] for t in threads if t["ended"]]
    out = [
        f"### Session `{session_id[:8]}`",
        "",
        f"- cwd: `{root['cwd']}`",
        f"- codex: `{root['cli_version']}`",
        f"- threads: {len(threads)} ({len(counted)} counted)",
        f"- wall time: {duration(min(starts), max(ends)) if starts else '-'}",
    ]
    limited = sorted((t for t in threads if t["rate_limits_last"]), key=lambda t: t["started"] or EPOCH)
    if limited:
        first, last = limited[0]["rate_limits_first"], max(limited, key=lambda t: t["ended"] or EPOCH)["rate_limits_last"]
        out.append(
            f"- rate limits ({last.get('plan_type') or 'plan unknown'}): "
            f"5h {window(first, 'primary')} -> {window(last, 'primary')}, "
            f"7d {window(first, 'secondary')} -> {window(last, 'secondary')}"
        )
    priced = prices is not None
    cost_head, cost_rule = (" Est. cost |", "---:|") if priced else ("", "")
    out += [
        "",
        f"| Thread | Role | Model / effort | Responses | Uncached in | Cached in | Output | Reasoning | Duration |{cost_head}",
        f"|---|---|---|---:|---:|---:|---:|---:|---:|{cost_rule}",
    ]
    unpriced: set[str] = set()
    by_model_cost: dict[str, float | None] = {}
    by_model: dict[str, Counter] = defaultdict(Counter)
    model_threads: Counter = Counter()
    for thread, model, usage in rows(threads, include_auto_review):
        label = thread["role"] + (f" ({thread['nickname']})" if thread["nickname"] else "")
        effort = thread["effort"] if model == thread["model"] else "?"
        out.append(
            f"| `{thread['id'][:8]}` | {label} | {model} / {effort or '-'} | {thread['responses'].get(model, 0)} | "
            f"{n(usage['input_tokens'] - usage['cached_input_tokens'])} | {n(usage['cached_input_tokens'])} | "
            f"{n(usage['output_tokens'])} | {n(usage['reasoning_output_tokens'])} | "
            f"{duration(thread['started'], thread['ended'])} |"
            + (f" {money(cost_of(usage, price_for(prices, model), prices['per']), prices)} |" if priced else "")
        )
        if priced:
            cost = cost_of(usage, price_for(prices, model), prices["per"])
            if cost is None:
                unpriced.add(model)
                by_model_cost[model] = None
            elif by_model_cost.get(model, 0) is not None:
                by_model_cost[model] = by_model_cost.get(model, 0) + cost
        by_model[model].update(usage)
        by_model[model]["responses"] += thread["responses"].get(model, 0)
        model_threads[model] += 1

    total: Counter = Counter()
    out += [
        "",
        f"| Model | Threads | Responses | Uncached in | Cached in | Output | Reasoning |{cost_head}",
        f"|---|---:|---:|---:|---:|---:|---:|{cost_rule}",
    ]
    for model, usage in sorted(by_model.items()):
        total.update(usage)
        out.append(
            f"| {model} | {model_threads[model]} | {usage['responses']} | "
            f"{n(usage['input_tokens'] - usage['cached_input_tokens'])} | {n(usage['cached_input_tokens'])} | "
            f"{n(usage['output_tokens'])} | {n(usage['reasoning_output_tokens'])} |"
            + (f" {money(by_model_cost.get(model), prices)} |" if priced else "")
        )
    known = [c for c in by_model_cost.values() if c is not None]
    total_cost = sum(known) if priced and known else None
    out.append(
        f"| **all** | {sum(model_threads.values())} | {total['responses']} | "
        f"{n(total['input_tokens'] - total['cached_input_tokens'])} | {n(total['cached_input_tokens'])} | "
        f"{n(total['output_tokens'])} | {n(total['reasoning_output_tokens'])} |"
        + (f" {'≥ ' if unpriced and total_cost is not None else ''}{money(total_cost, prices)} |" if priced else "")
    )
    if total["input_tokens"]:
        out += ["", f"Cached share of input: {100 * total['cached_input_tokens'] / total['input_tokens']:.1f}%"]
    if priced:
        out += ["", f"Est. cost uses API rates from `{prices['path']}` (per {prices['per']:,.0f} tokens). "
                "Subscription plans are metered by rate-limit windows, not by these prices."]
        if unpriced:
            out.append(f"No price for: {', '.join(sorted(unpriced))}; add them to the price file.")
    skipped = [t for t in threads if t not in counted]
    if skipped:
        out += ["", f"Excluded {len(skipped)} Codex auto-review thread(s); pass --include-auto-review to count them."]
    return "\n".join(out)


def render_json(session_id: str, threads: list[dict], prices: dict | None = None) -> str:
    def encode(value):
        return value.isoformat() if isinstance(value, datetime) else str(value)

    report: dict = {"session_id": session_id, "threads": threads}
    if prices:
        for thread in threads:
            thread["est_cost"] = {
                model: cost_of(usage, price_for(prices, model), prices["per"]) for model, usage in thread["usage"].items()
            }
        report["currency"] = prices["currency"]
    return json.dumps(report, indent=2, default=encode)


def cost_csv(usage: dict, model: str, prices: dict | None) -> str:
    cost = cost_of(usage, price_for(prices, model), prices["per"]) if prices else None
    return "" if cost is None else f"{cost:.6f}"


def render_csv(session_id: str, threads: list[dict], include_auto_review: bool, prices: dict | None = None) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["session_id", "thread_id", "role", "model", "effort", "responses", *FIELDS, "seconds", "est_cost"])
    for thread, model, usage in rows(threads, include_auto_review):
        seconds = (
            int((thread["ended"] - thread["started"]).total_seconds()) if thread["started"] and thread["ended"] else ""
        )
        writer.writerow(
            [session_id, thread["id"], thread["role"], model, thread["effort"] or "", thread["responses"].get(model, 0)]
            + [usage.get(field, 0) for field in FIELDS]
            + [seconds]
            + [cost_csv(usage, model, prices)]
        )
    return buffer.getvalue().rstrip("\n")


# --------------------------------------------------------------------------- compare


def summarize(threads: list[dict], include_auto_review: bool, prices: dict | None) -> dict:
    """Totals and per-role numbers for one session, used by compare."""
    counted = [t for t in threads if t["counted"] or include_auto_review]
    totals: Counter = Counter()
    roles: dict[str, Counter] = defaultdict(Counter)
    cost: float | None = 0.0 if prices else None
    role_cost: dict[str, float | None] = defaultdict(float)
    for thread, model, usage in rows(threads, include_auto_review):
        totals.update(usage)
        totals["responses"] += thread["responses"].get(model, 0)
        roles[thread["role"]].update(usage)
        if prices:
            value = cost_of(usage, price_for(prices, model), prices["per"])
            cost = None if value is None or cost is None else cost + value
            current = role_cost[thread["role"]]
            role_cost[thread["role"]] = None if value is None or current is None else current + value
    for thread in counted:
        roles[thread["role"]]["threads"] += 1
    starts = [t["started"] for t in threads if t["started"]]
    ends = [t["ended"] for t in threads if t["ended"]]
    seconds = int((max(ends) - min(starts)).total_seconds()) if starts and ends else None
    limited = sorted((t for t in threads if t["rate_limits_last"]), key=lambda t: t["started"] or EPOCH)
    window_delta = None
    if limited:
        first = (limited[0]["rate_limits_first"] or {}).get("primary") or {}
        last = (max(limited, key=lambda t: t["ended"] or EPOCH)["rate_limits_last"] or {}).get("primary") or {}
        if "used_percent" in first and "used_percent" in last:
            window_delta = float(last["used_percent"]) - float(first["used_percent"])
    return {
        "subagents": sum(1 for t in counted if t["role"] != "root"),
        "responses": totals["responses"],
        "uncached": totals["input_tokens"] - totals["cached_input_tokens"],
        "cached": totals["cached_input_tokens"],
        "output": totals["output_tokens"],
        "reasoning": totals["reasoning_output_tokens"],
        "cost": cost,
        "seconds": seconds,
        "window": window_delta,
        "roles": roles,
        "role_cost": role_cost,
        "cwd": next((t["cwd"] for t in threads if t["role"] == "root"), threads[0]["cwd"]),
    }


def delta(a, b) -> str:
    if a is None or b is None:
        return "-"
    diff = b - a
    if not a:
        return "new" if diff else "0"
    return f"{diff / a * 100:+.0f}%"


def render_compare(ids: tuple[str, str], sums: tuple[dict, dict], prices: dict | None) -> str:
    a, b = sums
    label_a, label_b = (f"`{sid[:8]}`" for sid in ids)
    count = lambda v: "-" if v is None else n(int(v))  # noqa: E731
    secs = lambda v: "-" if v is None else f"{v // 60}m{v % 60:02d}s"  # noqa: E731
    pct = lambda v: "-" if v is None else f"{v:+.1f} pp"  # noqa: E731
    metrics = [
        ("Subagents", "subagents", count),
        ("Responses", "responses", count),
        ("Uncached input", "uncached", count),
        ("Cached input", "cached", count),
        ("Output", "output", count),
        ("Reasoning", "reasoning", count),
        ("Wall time", "seconds", secs),
        ("5h window used", "window", pct),
    ]
    if prices:
        metrics.append(("Est. cost", "cost", lambda v: money(v, prices)))
    out = [
        f"### Compare {label_a} vs {label_b}",
        "",
        f"- A: {label_a} in `{a['cwd']}`",
        f"- B: {label_b} in `{b['cwd']}`",
        "",
        "| Metric | A | B | B vs A |",
        "|---|---:|---:|---:|",
    ]
    for title, key, fmt in metrics:
        change = "-" if key == "window" and (a[key] is None or b[key] is None) else (
            f"{b[key] - a[key]:+.1f} pp" if key == "window" else delta(a[key], b[key])
        )
        out.append(f"| {title} | {fmt(a[key])} | {fmt(b[key])} | {change} |")

    roles = sorted(set(a["roles"]) | set(b["roles"]), key=lambda r: (r != "root", r))
    cost_head = " Cost A | Cost B |" if prices else ""
    out += [
        "",
        f"| Role | Threads A | Threads B | Uncached in A | Uncached in B | Output A | Output B |{cost_head}",
        "|---|---:|---:|---:|---:|---:|---:|" + ("---:|---:|" if prices else ""),
    ]
    for role in roles:
        ra, rb = a["roles"].get(role, Counter()), b["roles"].get(role, Counter())
        line = (
            f"| {role} | {ra['threads']} | {rb['threads']} | "
            f"{n(ra['input_tokens'] - ra['cached_input_tokens'])} | {n(rb['input_tokens'] - rb['cached_input_tokens'])} | "
            f"{n(ra['output_tokens'])} | {n(rb['output_tokens'])} |"
        )
        if prices:
            ca = a["role_cost"].get(role) if role in a["roles"] else 0.0
            cb = b["role_cost"].get(role) if role in b["roles"] else 0.0
            line += f" {money(ca, prices)} | {money(cb, prices)} |"
        out.append(line)
    out += ["", "Single runs vary a lot; compare 2-3 runs of the same prompt before drawing conclusions."]
    return "\n".join(out)


# --------------------------------------------------------------------------- main


def find_session(groups: dict, prefix: str) -> str:
    matches = [sid for sid in groups if sid.startswith(prefix)]
    if len(matches) != 1:
        print(f"'{prefix}' matched {len(matches)} sessions; use a longer prefix", file=sys.stderr)
        raise SystemExit(2)
    return matches[0]


def load_threads(groups: dict, session_id: str) -> list[dict]:
    threads = [analyze(path, meta) for path, meta in groups[session_id]]
    threads.sort(key=lambda t: (t["role"] != "root", t["started"] or EPOCH))
    return threads



def use_utf8_output() -> None:
    """Reports contain characters such as "≥"; a Windows console's code page can't encode them."""
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "encoding", "").lower().replace("-", "") != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def main(argv: list[str]) -> int:
    use_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sessions-dir", type=Path, default=None, help="default: $CODEX_HOME/sessions or ~/.codex/sessions")
    parser.add_argument(
        "--prices", type=Path, default=None,
        help="JSON price file for cost estimates (default: $CODESAGE_PRICES or $CODEX_HOME/codesage-prices.json if present)",
    )
    commands = parser.add_subparsers(dest="command")

    list_cmd = commands.add_parser("sessions", help="list sessions, newest first")
    list_cmd.add_argument("--date", help="only scan one day (YYYY-MM-DD); much faster")
    list_cmd.add_argument("--limit", type=int, default=20)
    list_cmd.add_argument("--all", action="store_true", help="include sessions without subagents")

    report_cmd = commands.add_parser("report", help="usage report for one session")
    report_cmd.add_argument("session", nargs="?", help="session id or unique prefix (default: newest with subagents)")
    report_cmd.add_argument("--date", help="only scan one day (YYYY-MM-DD); much faster")
    report_cmd.add_argument("--format", choices=("md", "json", "csv"), default="md")
    report_cmd.add_argument("--include-auto-review", action="store_true", help="count Codex guardian threads in totals")

    compare_cmd = commands.add_parser("compare", help="compare two sessions side by side")
    compare_cmd.add_argument("session_a", help="baseline session id or unique prefix")
    compare_cmd.add_argument("session_b", help="session to compare against the baseline")
    compare_cmd.add_argument("--date", help="only scan one day (YYYY-MM-DD); both sessions must be on it")
    compare_cmd.add_argument("--include-auto-review", action="store_true", help="count Codex guardian threads in totals")

    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2

    prices = load_prices(args.prices) if args.command in ("report", "compare") else None
    sessions_dir = args.sessions_dir or default_sessions_dir()
    if not sessions_dir.is_dir():
        print(f"sessions directory not found: {sessions_dir}", file=sys.stderr)
        return 2
    groups = group_sessions(sessions_dir, args.date)
    if not groups:
        print("no rollout files found", file=sys.stderr)
        return 1

    if args.command == "sessions":
        listing = sorted(
            ((session_start(sid, items), sid, subagent_count(sid, items), items[0][1].get("cwd")) for sid, items in groups.items()),
            reverse=True,
        )
        print(f"{'started (UTC)':<17}  {'session':<8}  {'subagents':>9}  cwd")
        shown = 0
        for started, sid, subs, cwd in listing:
            if subs or args.all:
                print(f"{started:%Y-%m-%d %H:%M}  {sid[:8]}  {subs:>9}  {cwd}")
                shown += 1
                if shown >= args.limit:
                    break
        if not shown:
            print("(no sessions with subagents; pass --all to include solo sessions)")
        return 0

    if args.command == "compare":
        ids = (find_session(groups, args.session_a), find_session(groups, args.session_b))
        if ids[0] == ids[1]:
            print("both prefixes name the same session", file=sys.stderr)
            return 2
        sums = tuple(summarize(load_threads(groups, sid), args.include_auto_review, prices) for sid in ids)
        print(render_compare(ids, sums, prices))
        return 0

    if args.session:
        session_id = find_session(groups, args.session)
    else:
        candidates = [(session_start(sid, items), sid) for sid, items in groups.items() if subagent_count(sid, items)]
        if not candidates:
            print("no session with subagents found; pass a session id to report on a solo session", file=sys.stderr)
            return 1
        session_id = max(candidates)[1]

    threads = load_threads(groups, session_id)
    if args.format == "json":
        print(render_json(session_id, threads, prices))
    elif args.format == "csv":
        print(render_csv(session_id, threads, args.include_auto_review, prices))
    else:
        print(render_md(session_id, threads, args.include_auto_review, prices))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
