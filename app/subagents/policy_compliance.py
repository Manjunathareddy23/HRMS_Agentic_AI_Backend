"""Policy & Compliance Agent: answers only from approved policy, with verified citations."""

import re

from ..agents.registry import title_of
from ..agents.runtime import Run
from ..agents.schemas import PolicyAnswer, makes_forbidden_promise
from ..mcp_server import call_tool
from ..models import AgentRun
from ..policies import knowledge
from ..privacy import mask_pii
from ..skills import SKILLS
from ..tickets import add_event, set_status
from ..tools import ToolError
from .audit_override import handover_and_finish

PREFACE = {
    "en": "According to approved policy:", "es": "Según la política aprobada:", "fr": "Selon la politique approuvée :",
    "de": "Laut genehmigter Richtlinie:", "hi": "स्वीकृत नीति के अनुसार:",
}
NOT_FOUND = {
    "en": "I couldn't find this in any approved policy document, so I won't guess. A person will follow up.",
    "es": "No encontré esto en ningún documento de política aprobado, así que no voy a adivinar. Una persona le responderá.",
    "fr": "Je n'ai pas trouvé cette information dans une politique approuvée. Une personne vous répondra.",
    "de": "Dazu gibt es keine freigegebene Richtlinie, daher rate ich nicht. Eine Person meldet sich bei Ihnen.",
    "hi": "यह किसी स्वीकृत नीति दस्तावेज़ में नहीं मिला, इसलिए मैं अनुमान नहीं लगाऊँगा। एक व्यक्ति आपसे संपर्क करेगा।",
}


def answer_from_policy(run: Run, question: str, language: str) -> tuple[PolicyAnswer, list[dict], bool]:
    """The lead orchestrator asks the policy agent. Returns (answer, citations, verified)."""
    def draft(msg):
        answer, citations, verified = _draft_from_policy(run, msg.question, language)
        return {"found": answer.found, "answer": answer.answer, "citations": citations, "verified": verified}

    reply = run.delegate(run.lead, "policy_compliance", "answer_question", {"question": question}, draft,
                         SKILLS["policy-answer"])
    return PolicyAnswer(found=reply["found"], answer=reply["answer"]), reply["citations"], reply["verified"]


def _draft_from_policy(run: Run, question: str, language: str) -> tuple[PolicyAnswer, list[dict], bool]:
    """Retrieve over MCP, draft, then verify citations and promises."""
    user_id = run.ticket.requester_id if run.ticket else run.actor.id
    try:
        chunks = call_tool(run.db, user_id, "search_policies", {"query": question[:500]})["results"]
    except Exception as exc:
        raise ToolError("Policy search is unavailable right now. Please try again shortly.") from exc
    run.step("policy_compliance", "retrieve", f"{len(chunks)} approved excerpt(s) found over MCP.", tool="search_policies",
             input={"query": question}, output={"sources": [f"{c['policy_key']} v{c['version']} § {c['section']}" for c in chunks]})

    def offline():
        if not chunks:
            return {"found": False, "answer": NOT_FOUND.get(language, NOT_FOUND["en"]), "citations": []}
        wanted, top = set(knowledge.tokens(question)), chunks[0]
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", " ".join(top["text"].split())) if s.strip()]
        best = sorted(sorted(range(len(sentences)), key=lambda i: -len(wanted & set(knowledge.tokens(sentences[i]))))[:2])
        return {"found": True, "answer": f"{PREFACE.get(language, PREFACE['en'])} {' '.join(sentences[i] for i in best)}",
                "citations": [{"policy_key": top["policy_key"], "section": top["section"]}]}

    context = [f"[{c['policy_key']} § {c['section']}] {c['text']}" for c in chunks]
    simple = len(question) < 160 and len({c["policy_key"] for c in chunks}) <= 1
    result = run.llm("policy_compliance", [{"role": "user", "content": mask_pii(question)}], PolicyAnswer, offline,
                     context=context, workload="faq" if simple else "policy", skill=SKILLS["policy-answer"])
    answer: PolicyAnswer = result.data
    by_ref = {(c["policy_key"], c["section"]): c for c in chunks}
    cited = [by_ref[(c.policy_key, c.section)] for c in answer.citations if (c.policy_key, c.section) in by_ref]
    verified = (answer.found and bool(cited) and len(cited) == len(answer.citations)
                and not makes_forbidden_promise(answer.answer))
    run.step("policy_compliance", "draft_answer",
             "Answer verified against cited sources." if verified else "No verifiable, policy-supported answer.",
             status="ok" if verified or not answer.found else "denied", output=answer.model_dump(), llm=result)
    citations = [{k: c[k] for k in ("policy_key", "title", "version", "section")} for c in cited]
    # Anything not verified against a cited source is replaced, including the model's "not found" wording.
    if not verified:
        answer = PolicyAnswer(found=False, answer=NOT_FOUND.get(language, NOT_FOUND["en"]))
    return answer, citations, verified


def answer_ticket(run: Run) -> AgentRun:
    db, ticket = run.db, run.ticket
    answer, citations, verified = answer_from_policy(run, f"{ticket.title}. {ticket.description}", ticket.language)
    if not verified:
        return handover_and_finish(run, "No approved source covers this.", answer.answer)
    if not run.dry:
        sources = "; ".join(f"{c['title']} v{c['version']} § {c['section']}" for c in citations)
        ticket.resolution = f"{answer.answer}\n\nSources: {sources}"
        add_event(db, ticket, "answered", ticket.resolution, agent=title_of("policy_compliance"))
        ticket.resolved_by_agent = True
        set_status(db, ticket, "resolved", agent=title_of("policy_compliance"),
                   reason="Reopen or contest if this doesn't solve it.")
    return run.finish("completed", "completion")
