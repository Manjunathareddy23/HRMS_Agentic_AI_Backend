"""Structured agent outputs (validated before use) and the deterministic rules used offline and in degraded mode."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..tickets import CATEGORIES, DEPARTMENTS, PRIORITIES

Action = Literal["answer", "letter", "password_reset", "leave_request", "onboarding", "salary_adjustment",
                 "termination", "bank_change", "decompose", "human"]

# The field descriptions below are sent to the model as part of the JSON schema.
_ACTIONS = (
    "Choose what should happen next. "
    "answer: a question that company policy can answer, including 'can I ...?'. "
    "letter: wants an employment verification, experience or similar standard letter. "
    "password_reset: forgot password or locked out. "
    "leave_request: clearly asks to take a stated number of days of leave (not merely asking whether they can). "
    "onboarding: a new joiner needs accounts or equipment. "
    "salary_adjustment: asks for a raise, bonus or other change to pay level. "
    "termination: resignation or ending someone's employment. "
    "bank_change: change of bank account details. "
    "decompose: one request that needs work from several departments, such as a relocation. "
    "human: complaints, pay errors, expense claims to process, anything unclear or needing judgement."
)
_TOPICS = {key: name for key, (name, _) in CATEGORIES.items()} | {
    "policy": "general company rules such as conduct or dress code that belong to NO other topic",
}
_CATEGORY_HELP = (
    "The subject of the message, whether or not it is phrased as a question. "
    + "; ".join(f"{key}: {name}" for key, name in _TOPICS.items())
    + ". tax is for income tax deductions; payroll is for missing or wrong pay. A question about a topic belongs to that "
    "topic: 'what is the sick day rule?' is leave and 'can I claim my hotel?' is reimbursement, never policy."
)


class Triage(BaseModel):
    category: str = Field(description=_CATEGORY_HELP, json_schema_extra={"enum": list(CATEGORIES)})
    priority: str = Field(
        description="urgent: not paid, safety or harassment emergency. high: locked out, complaint, termination or "
                    "time critical. medium: normal requests. low: routine letters and policy questions.",
        json_schema_extra={"enum": PRIORITIES})
    intent: str = Field(max_length=200, description="One short sentence saying what the person wants.")
    action: Action = Field(description=_ACTIONS)
    departments: list[str] = Field(
        min_length=1,
        description="Every department that must act. Leave, letters, policy, complaints: HR Operations. Salary, pay "
                    "and tax: Payroll. Expense claims: Finance. Accounts and equipment: IT.",
        json_schema_extra={"items": {"type": "string", "enum": DEPARTMENTS}})
    confidence: float = Field(ge=0, le=1, description="How sure you are. Use below 0.55 if the request is vague.")
    leave_days: float | None = Field(default=None, gt=0, le=130, description="Only for leave_request: days asked for.")

    @field_validator("category")
    @classmethod
    def known_category(cls, v):
        if v not in CATEGORIES:
            raise ValueError(f"category must be one of {list(CATEGORIES)}")
        return v

    @field_validator("priority")
    @classmethod
    def known_priority(cls, v):
        if v not in PRIORITIES:
            raise ValueError(f"priority must be one of {PRIORITIES}")
        return v

    @field_validator("departments")
    @classmethod
    def known_departments(cls, v):
        if set(v) - set(DEPARTMENTS):
            raise ValueError(f"departments must be from {DEPARTMENTS}")
        return v


class Citation(BaseModel):
    policy_key: str = Field(description="Copied exactly from the [policy_key § section] heading of the excerpt used.")
    section: str = Field(description="Copied exactly from the same heading, without the policy_key.")


class PolicyAnswer(BaseModel):
    found: bool = Field(description=(
        "true if the reference material answers the question, even partly (for 'can I take days off?', how to request "
        "leave is an answer). false only if no excerpt applies."))
    answer: str = Field(min_length=1, max_length=4000, description=(
        "Answer in the employee's language using only facts in the reference material. Keep its numbers exact. "
        "Never promise or guarantee an outcome."))
    citations: list[Citation] = Field(default=[], description="Every excerpt the answer relies on; empty if not found.")


class ApprovalRecommendation(BaseModel):
    recommendation: Literal["approve", "reject", "review"] = Field(
        description="Based on policy, what should the approver do? approve: policy supports it; "
                    "reject: policy blocks it; review: edge case needing human judgement.")
    reasoning: str = Field(min_length=10, max_length=2000,
                           description="Step-by-step explanation of why, citing specific policy sections.")
    policy_references: list[Citation] = Field(default=[],
                                              description="Policy sections that informed this recommendation.")
    conditions: list[str] = Field(default=[],
                                  description="Any conditions or caveats (e.g., 'only if balance is sufficient').")


class ResolutionSummary(BaseModel):
    explanation: str = Field(min_length=10, max_length=3000,
                             description="Human-readable explanation of what was done and why, citing policies where relevant.")
    actions_taken: list[str] = Field(min_length=1,
                                     description="Each concrete action performed (e.g., 'Deducted 3 leave days').")
    policy_basis: list[Citation] = Field(default=[],
                                         description="Policy sections that authorise or govern this action.")
    outcome: str = Field(max_length=500,
                         description="One-sentence summary of the final result for the employee.")


class SubtaskPlan(BaseModel):
    title: str = Field(min_length=5, max_length=160)
    priority: str = Field(pattern="^(low|medium|high|urgent)$")
    due_in_days: int = Field(ge=1, le=180)


class DynamicAction(BaseModel):
    tool: str = Field(description="Name of the tool to call")
    args: dict = Field(default_factory=dict, description="Arguments for the tool")
    reason: str = Field(default="", description="Why this action is needed")


class DynamicResult(BaseModel):
    analysis: str = Field(description="Analysis of the ticket based on your instructions")
    actions: list[DynamicAction] = Field(default_factory=list, description="Tool actions to execute, if any")
    recommendation: str = Field(default="review", description="Final recommendation: resolve, escalate, or review")


_KEYWORDS = {
    "termination": r"\bterminat|\bresign|\blay.?off|\bdismiss|\bexit (my|the) (job|company)|end my employment",
    "relocation": r"relocat|\bvisa\b|moving to|transfer(ring)? to [a-z]+|immigration",
    "compensation": r"salary (increase|raise|adjustment|revision|hike)|pay raise|\braise my (pay|salary)|increment|promotion pay|\bbonus",
    "payroll": r"payslip|payroll|salary (was|is) (short|late|wrong|missing)|not (been )?paid|underpaid|overpaid|bank account|overtime pay",
    "tax": r"\btax(es)?\b|\btds\b|withholding|form.?16|\bw-?2\b",
    "reimbursement": r"reimburs|expense|\bclaim\b|receipt",
    "leave": r"\bleave\b|vacation|holiday|(days?|time) off|\bpto\b|maternity|paternity|sick day|vacaciones|urlaub|congé",
    "onboarding": r"onboard|new (joiner|hire|starter)|joining (on|next)|first day",
    "employee_letter": r"(employment|verification|experience|reference|noc) (verification )?letter|proof of employment|letter of employment",
    "it_access": r"password|log.?in|account (is )?locked|\bvpn\b|\blaptop\b|access to",
    "benefits": r"insurance|benefits?\b|health plan|pension|provident|wellness|remote work|work from home",
    "complaint": r"complain|harass|grievance|discriminat|bully|unsafe|unfair treatment|retaliat",
    "policy": r"\bpolicy\b|handbook|\brules?\b",
}
_QUESTION = re.compile(r"(?i)^\s*(how|what|can|could|is|are|am|when|where|which|who|do|does|will|why|cu[aá]nt|combien|wie)\b|\?\s*$|\?")
_DECIDES_LEAVE = re.compile(r"(?i)\b(apply|request(ing)?|need|take|taking|book|want)\b")
# "Can I…?" asks what is allowed; it must not silently become a request.
_ASKS_PERMISSION = re.compile(r"(?i)^\s*(how|can i|could i|may i|am i)\b")
_DAYS = re.compile(r"(?i)\b(\d{1,3}(?:\.5)?)\s*(working\s+)?days?\b")


def classify(title: str, description: str) -> dict:
    text = f"{title}\n{description}".lower()
    hits = {name: len(re.findall(pattern, text)) for name, pattern in _KEYWORDS.items()}
    hits = {k: v for k, v in hits.items() if v}
    if "complaint" in hits:
        category = "complaint"
    elif "termination" in hits:
        category = "termination"
    elif "employee_letter" in hits and not re.search(r"relocat|moving to", text):
        category = "employee_letter"  # "a letter for my visa" is a letter, not a relocation
    elif "relocation" in hits:
        category = "relocation"
    elif "compensation" in hits:
        category = "compensation"
    else:
        ranked = sorted((k for k in hits if k != "policy"), key=lambda k: -hits[k])
        category = ranked[0] if ranked else ("policy" if "policy" in hits else "other")

    departments = list(CATEGORIES[category][1])
    # A request that also touches another department is handled as one case across both.
    for other in hits:
        if other not in (category, "policy", "it_access", "benefits") and category not in ("complaint", "other", "policy", "employee_letter"):
            departments += [d for d in CATEGORIES[other][1] if d not in departments]

    is_question = bool(_QUESTION.search(description.strip()) or _QUESTION.search(title.strip()))
    days = _DAYS.search(text)
    if category == "complaint":
        action = "human"
    elif category == "termination":
        action = "answer" if is_question and "my" not in title.lower() and "policy" in hits else "termination"
    elif category == "compensation":
        action = "answer" if is_question and "policy" in hits else "salary_adjustment"
    elif re.search(r"(change|update|new)\b.{0,30}bank (account|details)", text):
        action = "bank_change"
    elif category == "relocation" or (len(departments) >= 2 and not is_question):
        action = "decompose"
    elif category == "employee_letter":
        action = "letter"
    elif category == "it_access" and re.search(r"password|locked|forgot", text):
        action = "password_reset"
    elif category == "leave" and days and _DECIDES_LEAVE.search(text) and not _ASKS_PERMISSION.search(description):
        action = "leave_request"
    elif category == "onboarding" and not is_question:
        action = "onboarding"
    elif is_question:
        action = "answer"
    else:
        action = "human"

    if re.search(r"urgent|asap|immediately|emergency|not (been )?paid|locked out", text):
        priority = "urgent" if re.search(r"not (been )?paid|emergency|harass|unsafe", text) else "high"
    elif category in ("complaint", "termination"):
        priority = "high"
    elif category in ("employee_letter", "policy") or action == "answer":
        priority = "low"
    else:
        priority = "medium"

    strong = [k for k in hits if k != "policy"]
    confidence = 0.35 if not hits else 0.92 if hits.get(category, 0) >= 2 else 0.84 if len(strong) <= 2 else 0.7
    return {
        "category": category, "priority": priority, "action": action, "departments": departments,
        "intent": title.strip()[:200] or description[:200], "confidence": confidence,
        "leave_days": float(days[1]) if days and action == "leave_request" else None,
    }


DEPARTMENT_PLANS = {
    "HR Operations": ("Prepare assignment letter and visa or policy paperwork", 14),
    "Payroll": ("Set up payroll and tax registration", 30),
    "Finance": ("Confirm budget and allowance", 10),
    "IT": ("Provision equipment and access", 21),
    "Legal": ("Review legal and compliance requirements", 14),
}

FORBIDDEN_PROMISES = re.compile(
    r"(?i)\b(guarantee[ds]?|we promise|(raise|increase|adjustment|visa|claim) (is|will be) approved|"
    r"you will (definitely|certainly|win|receive a raise))\b"
)


def makes_forbidden_promise(answer: str) -> bool:
    return any(
        FORBIDDEN_PROMISES.search(sentence) and not re.search(r"(?i)\b(not|cannot|can't|never|no)\b", sentence)
        for sentence in re.split(r"(?<=[.!?])\s+", answer)
    )
