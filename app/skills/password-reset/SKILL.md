---
name: password-reset
description: Send a one-time password reset link to the requester's work email.
agent: autonomous_resolution
tools: [send_password_reset]
version: 1
---
1. Only for the requester's own account.
2. Send the link to the registered work email. Never reveal or set a password.
3. Have the result verified, then stop.
