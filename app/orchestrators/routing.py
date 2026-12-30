"""Which lead orchestrator owns which departments."""

from ..agents.registry import ORCHESTRATORS

HR, PAYROLL = ORCHESTRATORS


def orchestrators_for(departments: list[str]) -> list[str]:
    finance = {"Payroll", "Finance"}
    lead = [PAYROLL] if set(departments) & finance else []
    if set(departments) - finance:
        lead.insert(0, HR)
    return lead
