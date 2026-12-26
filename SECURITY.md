# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| 4.x     | Yes       |
| < 4.0   | No        |

Only the latest release receives security fixes. Upgrade to the current
version before reporting.

## Reporting a Vulnerability

**Do not open a public issue for security vulnerabilities.**

Use [GitHub's private security advisory feature](https://github.com/HollowTheSilver/CascadeUI/security/advisories/new)
to report vulnerabilities confidentially. This keeps the details private
until a fix is released.

If you cannot use the advisory feature, contact the maintainer directly
via GitHub.

### What to Include

- A description of the vulnerability and its potential impact
- Steps to reproduce, including a minimal code snippet if possible
- The CascadeUI version, Python version, and discord.py version affected

### Response Timeline

- **Acknowledgement**: within 72 hours
- **Assessment and fix plan**: within 1 week
- **Patch release**: as soon as a fix is verified

## Scope

CascadeUI is a UI framework that runs inside a Discord bot process. It does
not handle authentication, network connections, or user credentials directly.
Security concerns most likely involve:

- **State injection** through crafted interaction payloads, `custom_id`
  forgery, or action-type collisions in user-registered reducers.
- **Persistence boundaries.** CascadeUI partitions persisted data across
  two namespaces: `registry` (view reattachment metadata) and `application`
  (app state, with scoped per-user and per-guild data stored under it).
  Nothing persists by default: a view opts in slot by slot through
  `persistent_slots`. A vulnerability here would involve data crossing a
  scope boundary it should not cross, such as one user reading another
  user's scoped state.
- **Persistence backends** exposed without access controls.
  `InMemoryBackend` is process-local and `SQLiteBackend` writes to a local
  file, so both inherit the host's filesystem boundary. `PostgresBackend`
  is the one shipped backend with a network surface: it takes credentials
  in a connection string, honors the caller's `sslmode`, and holds a
  dedicated `LISTEN`/`NOTIFY` connection for cross-process invalidation.
  Credential handling, `sslmode` forwarding, and `NOTIFY` payload
  construction are in scope. The connection string reaches `asyncpg`
  unparsed, so libpq's handling of it is not. Third-party backends
  implementing the `PersistenceBackend` Protocol are outside the library's
  trust boundary: report issues in shipped backends, and issues in
  third-party backends to those projects.
- **Information leakage** through ephemeral message handling, including the
  Continue button that keeps a private panel usable past Discord's 15-minute
  limit, and the time a panel shows only that button.
- **Access-control bypass** in `owner_only`, `allowed_users`,
  `required_permissions`, `interaction_check`, the check a modal
  submission passes against the panel or button that opened it, or the
  participant-registration path.

If you are unsure whether something qualifies as a security issue, report it
privately and let the maintainer assess.
