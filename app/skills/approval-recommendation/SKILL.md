---
name: approval-recommendation
description: Check policies and provide a recommendation with reasoning for the human approver.
agent: policy_compliance
tools: [search_policies, get_leave_balance]
version: 1
---
1. Search approved policy documents for rules governing this action type.
2. For leave requests, also check the employee's current leave balance.
3. Evaluate whether the request aligns with or violates policy.
4. Produce a clear recommendation (approve, reject, or review) with step-by-step reasoning.
5. Cite specific policy sections. Never guarantee an outcome — the human decides.
6. Flag any conditions or edge cases the approver should consider.
