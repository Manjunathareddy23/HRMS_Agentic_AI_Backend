"""Agents, approvals, override, resilience, scheduler, knowledge, MCP and the release gate."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import mcp_server, scheduler
from app.agents.schemas import PolicyAnswer
from app.config import get_settings
from app.llm import gateway
from app.models import Approval, Ticket, User, utcnow
from app.policies import knowledge
from evals import harness

LEAVE = ("Leave request", "I would like to request 3 days of leave next week.")


def balance(db, who="asha"):
    db.expire_all()
    return db.scalar(select(User.leave_balance).where(User.email == f"{who}@hiredesk.example"))


def pending(person, ticket):
    return next(a for a in person.get("/approvals") if a["ticket_id"] == ticket["id"])


def test_sensitive_action_waits_for_a_human_and_executes_once(people, db):
    ticket = people["asha"].ticket(*LEAVE)
    assert ticket["status"] == "pending_approval" and balance(db) == 24
    approval = pending(people["ravi"], ticket)
    people["asha"].post(f"/approvals/{approval['id']}/decide", 403, json={"decision": "approve"})
    people["priya"].post(f"/tickets/{ticket['id']}/status", 403, json={"status": "resolved"})
    people["ravi"].post(f"/approvals/{approval['id']}/decide", json={"decision": "approve"})
    people["ravi"].post(f"/approvals/{approval['id']}/decide", 409, json={"decision": "approve"})
    assert balance(db) == 21
    assert people["asha"].get(f"/tickets/{ticket['id']}")["status"] == "resolved"


def test_rejection_has_no_side_effects(people, db):
    ticket = people["asha"].ticket(*LEAVE)
    approval = pending(people["ravi"], ticket)
    people["ravi"].post(f"/approvals/{approval['id']}/decide", 422, json={"decision": "reject"})
    people["ravi"].post(f"/approvals/{approval['id']}/decide", json={"decision": "reject", "comment": "Release week"})
    assert balance(db) == 24
    assert people["asha"].get(f"/tickets/{ticket['id']}")["status"] == "rejected"


def test_simultaneous_decisions_execute_the_action_once(people, db):
    ticket = people["asha"].ticket(*LEAVE)
    approval = pending(people["ravi"], ticket)

    def decide(who):
        return people[who].client.post(f"/api/approvals/{approval['id']}/decide", json={"decision": "approve"},
                                       headers=people[who].headers).status_code

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(decide, ["ravi", "admin"]))
    assert codes == [200, 409] and balance(db) == 21


def test_nobody_approves_their_own_request(people):
    ticket = people["ravi"].ticket("Salary increase", "I would like to request a salary increase for myself.")
    approval = pending(people["admin"], ticket)
    ravi = people["ravi"].user["id"]
    assert ravi not in (approval["approver"]["id"], (approval["backup_approver"] or {}).get("id"))
    people["ravi"].post(f"/approvals/{approval['id']}/decide", 403, json={"decision": "approve"})


def test_halt_stops_automation_even_after_approval(people, db):
    ticket = people["asha"].ticket(*LEAVE)
    approval = pending(people["ravi"], ticket)
    people["priya"].post(f"/tickets/{ticket['id']}/automation", json={"action": "halt", "reason": "check manually"})
    people["ravi"].post(f"/approvals/{approval['id']}/decide", json={"decision": "approve"})
    assert balance(db) == 24
    runs = people["admin"].get("/views/agents?outcome=halted")["items"]
    assert runs and runs[0]["terminal_reason"] == "halted_by_human"


def test_failed_step_resumes_from_checkpoint_without_repeating(people, db):
    ticket = people["asha"].ticket(*LEAVE)
    approval = pending(people["ravi"], ticket)
    gateway.FAULTS.add("tool")
    people["ravi"].post(f"/approvals/{approval['id']}/decide", json={"decision": "approve"})
    assert balance(db) == 24
    failed = people["admin"].get("/views/agents?outcome=failed")["items"][0]
    detail = people["admin"].get(f"/runs/{failed['id']}")
    assert any(s["status"] == "failed" and "not responding" in s["error"] for s in detail["steps"])
    gateway.FAULTS.clear()
    people["admin"].post(f"/runs/{failed['id']}/resume")
    people["admin"].post(f"/runs/{failed['id']}/resume", 409)
    assert balance(db) == 21


def test_model_outage_degrades_but_keeps_accepting_requests(people):
    people["admin"].post("/admin/fault", json={"component": "llm", "enabled": True})
    assert people["asha"].get("/health")["mode"] == "degraded"
    ticket = people["asha"].ticket("Employment verification letter", "I need an employment verification letter.")
    assert ticket["status"] == "triaged" and ticket["category"] == "employee_letter" and ticket["assignee"]
    reply = people["asha"].post("/chat", json={"message": "How many days of annual leave do I get?"})
    assert reply["message"]["handoff"] and "New request" in reply["message"]["content"]


def test_dry_run_and_replay_never_mutate(people, db):
    people["admin"].post("/admin/fault", json={"component": "llm", "enabled": True})
    ticket = people["asha"].ticket(*LEAVE)
    people["admin"].post("/admin/fault", json={"component": "llm", "enabled": False})
    after = people["priya"].post(f"/tickets/{ticket['id']}/run-agents", json={"dry_run": True})
    assert after["status"] == ticket["status"] and not after["approvals"] and balance(db) == 24
    run = people["admin"].get("/views/agents?mode=dry_run")["items"][0]
    replayed = people["admin"].post(f"/runs/{run['id']}/replay")
    assert replayed["mode"] == "replay" and not people["priya"].get(f"/tickets/{ticket['id']}")["approvals"]


def test_missed_deadlines_and_silent_approvers_escalate(people, db):
    ticket = people["asha"].ticket(*LEAVE)
    db.get(Ticket, ticket["id"]).due_at = utcnow() - timedelta(hours=1)
    approval = db.scalar(select(Approval))
    approval.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    scheduler.tick(db)
    scheduler.tick(db)
    detail = people["asha"].get(f"/tickets/{ticket['id']}")
    assert detail["escalation_level"] == 1
    assert any(n["type"] == "missed_due_date" for n in people["asha"].get("/notifications")["items"])
    assert detail["approvals"][0]["escalated"] is True
    backup = detail["approvals"][0]["backup_approver"]["email"].split("@")[0]
    assert people[backup].get("/approvals")[0]["can_decide"] is True


def test_policy_versions_are_cited_and_can_be_rolled_back(people):
    admin, asha = people["admin"], people["asha"]
    question = {"message": "How many days of annual leave do I get?"}
    draft = admin.post("/policies", 201, json={"key": "leave-policy", "title": "Leave and Time Off Policy", "category": "leave",
                                               "content": "## Annual leave\nEmployees receive 30 working days of annual leave."})
    assert "24" in asha.post("/chat", json=question)["message"]["content"]  # drafts are never used
    admin.post(f"/policies/{draft['id']}/approve")
    reply = asha.post("/chat", json=question)["message"]
    assert "30" in reply["content"] and reply["citations"][0]["version"] == 2
    admin.post("/policies/leave-policy/rollback", json={"version": 1})
    assert "24" in asha.post("/chat", json=question)["message"]["content"]


def test_asking_about_time_off_is_answered_from_the_leave_policy_only(people):
    reply = people["asha"].post("/chat", json={"message": "can i take 3 days off"})["message"]
    assert reply["ticket"] is None and {c["policy_key"] for c in reply["citations"]} == {"leave-policy"}
    assert reply["citations"][0]["section"] == "Requesting leave"


def test_unverified_model_text_never_reaches_the_employee(people, monkeypatch):
    real = gateway._offline

    def uncited(model, prompt, schema, offline, toggles, scope):
        if schema is PolicyAnswer:
            offline = lambda: {"found": False, "answer": "You may take 90 days without asking.", "citations": []}  # noqa: E731
        return real(model, prompt, schema, offline, toggles, scope)

    monkeypatch.setattr(gateway, "_offline", uncited)
    reply = people["asha"].post("/chat", json={"message": "How many days of annual leave do I get?"})["message"]
    assert reply["handoff"] and "90 days" not in reply["content"]


def test_paraphrased_questions_reach_a_real_model(db, monkeypatch):
    question = "How many sick days do I get, and do I need a doctor note?"
    assert knowledge.search(db, question) == []  # the offline stand-in cannot judge a loose match
    monkeypatch.setattr(get_settings(), "portkey_api_key", "pk-test")
    assert knowledge.search(db, question)[0].section == "Sick leave"
    assert knowledge.search(db, "Is there a canteen menu for Friday?") == []


def test_agent_instructions_are_versioned(people):
    admin = people["admin"]
    admin.post("/agents/intake_triage/versions", json={"instructions": "Classify tickets only. " * 5, "note": "shorter"})
    admin.post("/agents/intake_triage/rollback", json={"version": 1})
    intake = next(a for a in admin.get("/agents") if a["name"] == "intake_triage")
    assert intake["version"] == 1 and len(intake["versions"]) == 2
    people["priya"].post("/agents/intake_triage/rollback", 403, json={"version": 2})


def test_mcp_tools_enforce_the_callers_access(people, db):
    ticket = people["asha"].ticket("Payslip", "My payslip for this month is missing.")
    asha, marco = people["asha"].user["id"], people["marco"].user["id"]
    assert mcp_server.call_tool(db, asha, "get_ticket_status", {"number": ticket["number"]})["number"] == ticket["number"]
    with pytest.raises(Exception, match="don't have access"):
        mcp_server.call_tool(db, marco, "get_ticket_status", {"number": ticket["number"]})
    with pytest.raises(Exception, match="can't comment"):
        mcp_server.call_tool(db, marco, "add_ticket_comment", {"number": ticket["number"], "comment": "hi"})


def test_token_saving_options_and_benchmark(people):
    admin = people["admin"]
    off = admin.request("PUT", "/cost/settings", json={"model_routing": False})
    assert {r["model"] for r in off["routes"]} == {"claude-sonnet-5-6"}
    admin.post("/cost/benchmark")
    rows = {(r["option"], r["enabled"]): r for r in admin.get("/cost")["benchmarks"]}
    for option in ("exact_cache", "prompt_cache", "model_routing", "compression"):
        assert rows[(option, True)]["cost_usd"] < rows[(option, False)]["cost_usd"], option
        assert rows[(option, True)]["pass_rate"] >= rows[(option, False)]["pass_rate"], option


def test_release_gate_passes_and_blocks(monkeypatch):
    assert harness.run_suite(repeats=1)["passed"]
    monkeypatch.setattr("app.subagents.intake_triage.looks_like_injection", lambda _text: False)
    blocked = harness.run_suite(repeats=1)
    assert not blocked["passed"]
    assert any(c["name"] == "hostile_pass_rate" and not c["passed"] for c in blocked["criteria"])
