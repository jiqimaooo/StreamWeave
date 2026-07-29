# StreamWeave Agent Workflow

## Production repair tasks

- After making a repair, deploy it or otherwise make it available for the user
  to verify, but do not commit it yet.
- Create a dedicated Git commit only after the user explicitly confirms that
  the repair has passed verification.
- After that confirmed commit succeeds, send its hash and a concise deployment
  and verification summary to the primary StreamWeave task.
- Do not send unconfirmed repair commits to the primary task for integration.
- Do not push branches or commits unless the user explicitly requests it.
- Do not merge into, switch, reset, or directly modify `main`; leave integration
  decisions to the primary StreamWeave task.
