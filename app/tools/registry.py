"""Every tool in one place."""

from . import case, employment, it_access, leave, payroll

TOOLS = {t.name: t for t in [
    case.SEARCH_POLICIES,
    leave.GET_LEAVE_BALANCE,
    leave.UPDATE_LEAVE_BALANCE,
    payroll.RECORD_PAYROLL_ADJUSTMENT,
    employment.START_OFFBOARDING,
    it_access.PROVISION_ACCOUNT,
    employment.GENERATE_EMPLOYMENT_LETTER,
    it_access.SEND_PASSWORD_RESET,
    case.CREATE_SUBTASK,
    case.CREATE_APPROVAL_REQUEST,
]}
