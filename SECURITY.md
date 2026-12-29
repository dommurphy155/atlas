# Security policy

Atlas is a single-operator, local-first product. The dashboard binds to
loopback; the proxy binds to loopback by default. There is one administrator
account by design — no multi-admin, no organisations.

## Reporting a vulnerability

Open a private security advisory on GitHub, or email the maintainer.
Please include: affected component, reproduction steps, and impact.
Do not open a public issue for credential-handling or auth-bypass bugs.

## Threat model (summary)

- **Localhost is the boundary.** The dashboard never binds beyond loopback;
  same-host nginx may terminate TLS in front of it. The proxy refuses to
  start on a non-loopback bind without `ATLAS_API_TOKEN`.
- **A dashboard session is powerful.** Chat spawns real agent CLIs and PTY
  terminals, so a hijacked session is effectively code execution on the
  host. Treat the machine and the session cookie accordingly.
- **Keys never leave the machine.** Upstream API keys are stored in local
  files (0600), masked in the UI, and never sent anywhere except the
  configured provider endpoints.
- **Fail-closed where it matters.** The audit chain refuses to start under
  TLS without its HMAC key; first-admin creation happens only in the local
  setup wizard.
- **Password-only by design.** This is a local, single-admin product: one
  Argon2id password (hashed at rest) plus session cookie, CSRF, and
  exponential login lockout. Once logged in there is deliberately no
  password re-auth for any action (operator decision) — the session
  cookie is the credential, so protect it like one. There is
  deliberately no second factor, recovery-code, or envelope-encryption
  machinery — the deployment never leaves loopback except behind same-host
  TLS termination.

Full details: `docs/dashboard/THREAT_MODEL.md` (local) and
`dashboard/api/security.py`.
