# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in **LLM Graph Builder**, please do **not** open a public GitHub issue.

Instead, report it privately via one of the following channels:

1. **GitHub Security Advisories**: Use the [Report a vulnerability](https://github.com/neo4j-labs/llm-graph-builder/security/advisories/new) form on this repository.
2. **Email**: Contact the maintainers at `security@neo4j.com` with details of the issue, reproduction steps, and potential impact.

We will acknowledge receipt within 3 business days and coordinate a fix and disclosure timeline with you.

## Supported Versions

Security fixes are applied to the active release branches (`main`, `staging`, and `dev`). Deployments should track the latest commit on `main` or the latest tagged release containing the security patch.

## Security Hardening Checklist for Deployments

- Set `ENV=PROD`
- Set `AUTHENTICATION_REQUIRED=true` and configure `AUTH0_DOMAIN`
- Set `ALLOWED_FRONTEND_ORIGINS` to your explicit frontend origin(s) (never `*`)
- Set a strong random `SESSION_SECRET`
- Rotate any exposed database or cloud credentials and never commit secrets to source control
