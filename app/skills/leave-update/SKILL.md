---
name: leave-update
description: Deduct approved leave from the requester's balance.
agent: workflow_execution
tools: [update_leave_balance]
version: 1
---
1. Confirm a human approval is recorded.
2. Deduct the approved number of days once.
3. Report the remaining balance.
