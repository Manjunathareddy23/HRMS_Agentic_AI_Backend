---
name: approval-request
description: Pause a sensitive action and ask an eligible person to decide.
agent: approval_gatekeeper
tools: [create_approval_request]
version: 1
---
1. Summarise what is requested and by whom.
2. Choose an approver who is neither the requester nor the subject, plus a backup.
3. Checkpoint the case and stop. Only a recorded human decision continues it.
