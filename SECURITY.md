# Security Policy

## Report a vulnerability privately

If you discover a security vulnerability in PocketAgent, open the repository's
[Security Advisories][security-advisories] page and select **Report a vulnerability**. Use this private channel for
suspected OAuth credential exposure, commands executed without authorization, unauthorized file access or changes,
and other security issues.

Do not post vulnerability details in public issues, pull requests, or discussions. If you cannot access the private
reporting form, do not use a public issue as a fallback for sharing sensitive details.

## What to include

- The affected PocketAgent version or commit SHA, and your operating system and version.
- The affected feature and any relevant configuration details, with secrets and personal information removed.
- What you expected to happen, what actually happened, and what data or permissions may be affected.
- Any relevant, redacted error messages or log excerpts. Use `[REDACTED]` for removed values and synthetic data
  for examples.

Never include real OAuth tokens, API keys, passwords, `.env` files, private session files, or unredacted logs.
If a credential may have been exposed, revoke or rotate it with the provider immediately. Do not wait for a response
before taking action.

[security-advisories]: https://github.com/zanta0529/pocket-agent/security/advisories
