---
name: payroll-adjustment
description: Queue an approved salary or bank detail change for payroll.
agent: workflow_execution
tools: [record_payroll_adjustment]
version: 1
---
1. Confirm a human approval is recorded.
2. Queue the change for the next payroll run once.
3. Report the payroll reference.
