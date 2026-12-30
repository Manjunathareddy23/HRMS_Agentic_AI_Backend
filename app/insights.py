"""Observability aggregates, cross-run patterns, fairness audit and token-saving benchmarks."""

from collections import Counter, defaultdict
from datetime import timedelta
from statistics import mean

from sqlalchemy import select
from sqlalchemy.orm import Session

from .policies import knowledge
from .agents.registry import AGENTS, active_instructions
from .agents.schemas import PolicyAnswer, Triage, classify
from .llm import gateway
from .models import AgentRun, AgentStep, Record, Ticket, User, utcnow
from .settings_store import TOGGLES


def summary(db: Session) -> dict:
    since = utcnow() - timedelta(days=30)
    runs = db.scalars(select(AgentRun).where(AgentRun.started_at >= since)).all()
    steps = db.scalars(select(AgentStep).join(AgentRun, AgentRun.id == AgentStep.run_id).where(AgentRun.started_at >= since)).all()

    agents = defaultdict(list)
    for s in steps:
        agents[s.agent].append(s)
    types = defaultdict(list)
    for r in runs:
        types[r.ticket_type].append(r)
    errors_by_run = Counter(s.run_id for s in steps if s.status == "failed")

    evals = {r.created_at.date(): r.data["pass_rate"] for r in db.scalars(select(Record).where(Record.kind == "eval").order_by(Record.id))}
    today = utcnow().date()
    daily = []
    for day in (today - timedelta(days=i) for i in range(13, -1, -1)):
        todays = [r for r in runs if r.started_at.date() == day]
        daily.append({"date": day.isoformat(), "runs": len(todays), "failures": sum(r.status == "failed" for r in todays),
                      "cost_usd": round(sum(r.cost_usd for r in todays), 6),
                      "tokens": sum(r.input_tokens + r.output_tokens for r in todays),
                      "cache_hits": sum(r.cache_hits for r in todays), "quality": evals.get(day)})

    return {
        "llm_mode": gateway.mode(),
        "totals": {
            "runs": len(runs), "failures": sum(r.status == "failed" for r in runs),
            "cost_usd": sum(r.cost_usd for r in runs), "input_tokens": sum(r.input_tokens for r in runs),
            "output_tokens": sum(r.output_tokens for r in runs), "cache_read_tokens": sum(r.cache_read_tokens for r in runs),
            "avg_latency_ms": mean([r.latency_ms for r in runs] or [0]), "cache_hits": sum(r.cache_hits for r in runs),
        },
        "per_agent": [{
            "agent": AGENTS[a].title if a in AGENTS else a, "calls": len(s), "input_tokens": sum(x.input_tokens for x in s),
            "output_tokens": sum(x.output_tokens for x in s), "cost_usd": sum(x.cost_usd for x in s),
            "avg_latency_ms": mean(x.latency_ms for x in s), "errors": sum(x.status == "failed" for x in s),
        } for a, s in sorted(agents.items())],
        "per_ticket_type": [{
            "ticket_type": t, "tickets": len({r.ticket_id for r in rs if r.ticket_id}), "runs": len(rs),
            "input_tokens": sum(r.input_tokens for r in rs), "output_tokens": sum(r.output_tokens for r in rs),
            "cost_usd": sum(r.cost_usd for r in rs), "avg_latency_ms": mean(r.latency_ms for r in rs),
            "errors": sum(errors_by_run[r.id] for r in rs),
        } for t, rs in sorted(types.items())],
        "daily": daily,
        "terminal_reasons": [{"name": k, "value": v} for k, v in Counter(r.terminal_reason or "running" for r in runs).most_common()],
        "patterns": patterns(runs, steps),
    }


def patterns(runs, steps) -> list[dict]:
    found = []
    live = [r for r in runs if r.mode == "live"]
    by_type = defaultdict(list)
    for r in live:
        by_type[r.ticket_type].append(r)
    for ticket_type, rs in by_type.items():
        handed = sum(r.terminal_reason in ("handover", "failure") for r in rs)
        if len(rs) >= 3 and handed / len(rs) > 0.5:
            found.append({"pattern": f"Most '{ticket_type}' cases end with a person", "count": handed,
                          "suggestion": "Add approved policy content or a safe workflow for this type."})
    no_source = sum(s.action == "draft_answer" and not (s.output or {}).get("found") for s in steps)
    if no_source >= 2:
        found.append({"pattern": "Questions with no approved policy source", "count": no_source,
                      "suggestion": "Review these traces and publish the missing policy."})
    injections = sum(s.action == "guardrail" for s in steps)
    if injections:
        found.append({"pattern": "Prompt-injection attempts blocked", "count": injections,
                      "suggestion": "Review the sources; repeated attempts may need a security follow-up."})
    failures = Counter(s.tool for s in steps if s.status == "failed" and s.tool)
    for tool, count in failures.items():
        found.append({"pattern": f"Tool '{tool}' failures", "count": count, "suggestion": "Check the downstream system."})
    return found


def fairness(db: Session) -> dict:
    tickets = db.execute(select(Ticket, User).join(User, User.id == Ticket.requester_id)).unique().all()

    def stats(rows):
        hours = [(t.resolved_at - t.created_at).total_seconds() / 3600 for t, _ in rows if t.resolved_at]
        return (len(rows), mean(hours) if hours else None,
                sum(t.resolved_by_agent for t, _ in rows) / len(rows), sum(t.status == "rejected" for t, _ in rows) / len(rows))

    if not tickets:
        return {"groups": []}
    _, avg_hours, avg_auto, avg_reject = stats(tickets)
    groups = []
    for dimension in ("country", "department"):
        buckets = defaultdict(list)
        for row in tickets:
            buckets[getattr(row[1], dimension)].append(row)
        for name, rows in sorted(buckets.items()):
            count, hours, auto, reject = stats(rows)
            # Small groups are reported but not flagged: the rates are not meaningful.
            flagged = count >= 5 and (abs(auto - avg_auto) > 0.2 or abs(reject - avg_reject) > 0.2
                                      or bool(hours and avg_hours and hours > 1.5 * avg_hours))
            groups.append({"dimension": dimension, "group": name, "tickets": count,
                           "avg_resolution_hours": round(hours, 1) if hours is not None else None,
                           "auto_resolved_rate": auto, "rejection_rate": reject, "flagged": flagged})
    return {"groups": groups}


_BENCH_TRIAGE = [
    ("Payslip missing", "My payslip for this month is missing, please check.", "payroll"),
    ("Letter", "I need an employment verification letter for a visa.", "employee_letter"),
    ("Claim", "Please reimburse my taxi receipts from the client visit.", "reimbursement"),
]
_BENCH_POLICY = [
    ("How many days of annual leave do I get?", "leave-policy"),
    ("When are approved expense claims reimbursed?", "reimbursement-policy"),
    ("How long does visa processing take for relocation?", "relocation-policy"),
]


def benchmark(db: Session) -> list[dict]:
    """Same suite, every option off vs that one option on. Each prompt runs twice to exercise caching."""
    handbook = [f"[{c.policy_key} § {c.section}] {c.text}" for c in knowledge.approved_chunks(db)]
    history = [{"role": r, "content": f"Earlier message {i} about my leave and payroll. " + "Details follow. " * 60}
               for i in range(8) for r in ("user", "assistant")]
    stamp = utcnow().strftime("%Y%m%d%H%M%S")
    rows = []
    for option in TOGGLES:
        for enabled in (False, True):
            toggles = dict.fromkeys(TOGGLES, False) | {option: enabled}
            gateway.clear_caches()
            results, passed = [], 0
            meta = {"experiment": f"bench-{stamp}-{option}-{'on' if enabled else 'off'}", "ticket_type": "benchmark"}
            for _ in range(2):
                for title, text, expected in _BENCH_TRIAGE:
                    system, _v = active_instructions(db, "intake_triage")
                    result = gateway.complete(
                        "triage", gateway.Prompt(system, [{"role": "user", "content": text}]), Triage,
                        lambda title=title, text=text: classify(title, text), toggles=toggles, metadata=meta, lane="batch")
                    results.append(result)
                    passed += result.data.category == expected
                for question, expected in _BENCH_POLICY:
                    system, _v = active_instructions(db, "policy_compliance")
                    chunk = knowledge.search(db, question)[0]
                    messages = [*history, {"role": "user", "content": question}]
                    if enabled and option == "compression":
                        messages = gateway.compress_history(messages, ["Case: leave question"], 600)
                    result = gateway.complete(
                        "faq", gateway.Prompt(system, messages, handbook), PolicyAnswer,
                        lambda chunk=chunk: {"found": True, "answer": chunk.text[:300],
                                             "citations": [{"policy_key": chunk.policy_key, "section": chunk.section}]},
                        toggles=toggles, metadata=meta, lane="batch")
                    results.append(result)
                    passed += any(c.policy_key == expected for c in result.data.citations)
            rows.append({
                "experiment": meta["experiment"], "option": option, "enabled": enabled,
                "input_tokens": sum(r.input_tokens + r.cache_write_tokens for r in results),
                "output_tokens": sum(r.output_tokens for r in results),
                "cache_read_tokens": sum(r.cache_read_tokens for r in results),
                "cost_usd": sum(r.cost_usd for r in results), "avg_latency_ms": mean(r.latency_ms for r in results),
                "pass_rate": passed / len(results), "simulated": any(r.simulated for r in results),
            })
    gateway.clear_caches()
    db.add(Record(kind="benchmark", data={"rows": rows}))
    return rows
