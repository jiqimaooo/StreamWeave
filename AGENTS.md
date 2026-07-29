# StreamWeave Agent Workflow

## Production repair tasks

- After every completed repair, create a dedicated Git commit containing only
  that repair and its directly related tests.
- Send the commit hash and a concise deployment/verification summary to the
  primary StreamWeave task so it can incorporate the change deliberately.
- Do not push branches or commits unless the user explicitly requests it.
- Do not merge into, switch, reset, or directly modify `main`; leave integration
  decisions to the primary StreamWeave task.
