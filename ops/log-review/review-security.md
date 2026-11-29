
## Your perspective: security reviewer

A separate software engineering review also runs; focus on security. Check in
particular:
- Secrets, tokens, API keys or message content cannot reach logs, replies, errors
  or tool output through this change.
- No input from a chat, a tool result or a web page can now reach a shell command,
  a file path, a SQL query or a tool argument without validation.
- No permission, sandbox, allowlist, owner check or rate limit is bypassed or
  loosened, and no tool can do more than before.
- Error handling fails closed: on an unexpected error the code refuses or stops,
  it does not continue with a default that grants more.
- No new dependency, network endpoint or file location outside the workspace.
- Then answer as described above. The LAST line must be exactly `VERDICT: APPROVE` or
  `VERDICT: BLOCK`. When unsure, BLOCK.
