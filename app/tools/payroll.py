"""Payroll tools."""

from .base import NoArgs, Tool


def _payroll_adjustment(ctx, _args):
    return {"reference": f"PAY-ADJ-{ctx.ticket.id:05d}", "status": "queued for the next payroll run"}


RECORD_PAYROLL_ADJUSTMENT = Tool("record_payroll_adjustment", "Queue an approved payroll change", True, NoArgs,
                                 _payroll_adjustment, approval="salary_adjustment")
