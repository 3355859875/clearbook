# Security Policy

Clearbook processes financial ledgers, settlement statements, and audit trails. Security issues are taken seriously.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities. Use GitHub's **Report a vulnerability** button under the repository's **Security** tab, including reproduction steps and potential impact.

## Scope & Deployment Notes

- **Transport & Auth**: Clearbook v0.1 is designed for local or private-network deployment behind an authenticated reverse proxy (e.g., Caddy / Nginx with TLS and SSO/Basic Auth). Do not expose `:8420` directly to the public internet without an authentication layer in front.
- **Untrusted Memo Content**: Bank transfer memos and customer notes are untrusted external strings. Clearbook escapes all rendered fields in the web UI and restricts MCP agents to read-only inspection plus `pending` proposals without approval privileges.
