---
title: "Self-hosted Supabase Auth settings: where they live now"
schema_type: common
status: published
owner: core-maintainer
purpose: "Explain that non-prod GoTrue settings are GOTRUE_* environment variables in homelab-infra, not a config push from supabase/config.toml, and map the [auth] keys that matter to their variables."
tags:
  - deployment
  - guide
  - infrastructure
---

Staging and dev run on the self-hosted Supabase stack from
[ADR-032](../planning/adr/adr-032-non-prod-self-hosted-supabase.md), not a Supabase Cloud
project. `supabase config push` deploys Auth settings through the Supabase Cloud Management
API, which a self-hosted stack does not expose, so
`.github/workflows/supabase-staging.yml` no longer runs it. Production is unchanged: it stays on
Supabase Cloud and `supabase-production.yml` still pushes `supabase/config.toml` there.

## Where the settings live

GoTrue reads `GOTRUE_*` environment variables. For staging and dev they are set in the
`homelab-infra` repository, in `services/cyo-supabase` (non-secret values in the compose file or
`stack.env`, secrets through Infisical). The authoritative variable list and the stack runbook
are `services/cyo-supabase/RUNBOOK.md` in `homelab-infra`.

`supabase/config.toml` still matters in two ways: `supabase start` uses it for the local stack,
and the production push uses its `[auth]` block plus `[remotes.production.auth]`. An Auth change
made there therefore reaches local and production only. Make the same change in
`homelab-infra` or non-prod drifts.

## Key mapping

The variable names below are GoTrue's upstream names. Confirm each against the image version
pinned in `services/cyo-supabase` before relying on it; entries marked (verify) are the ones
most likely to differ by version or to invert the meaning of the `config.toml` key.

| `config.toml` key | GoTrue variable | Note |
| --- | --- | --- |
| `[auth] site_url` | `GOTRUE_SITE_URL` | Staging value was `[remotes.staging.auth] site_url`: `https://cyo-staging.williamshome.family` |
| `[auth] additional_redirect_urls` | `GOTRUE_URI_ALLOW_LIST` | Comma-separated. Staging overlay: `https://cyo-staging.williamshome.family/**` and `https://cyo-dev.williamshome.family/**` |
| `[auth] jwt_expiry` | `GOTRUE_JWT_EXP` | Seconds |
| `[auth] enable_refresh_token_rotation` | `GOTRUE_SECURITY_REFRESH_TOKEN_ROTATION_ENABLED` | (verify) |
| `[auth] refresh_token_reuse_interval` | `GOTRUE_SECURITY_REFRESH_TOKEN_REUSE_INTERVAL` | Seconds |
| `[auth] enable_signup` | `GOTRUE_DISABLE_SIGNUP` | Inverted: `enable_signup = true` is `false` |
| `[auth] enable_anonymous_sign_ins` | `GOTRUE_EXTERNAL_ANONYMOUS_USERS_ENABLED` | |
| `[auth] enable_manual_linking` | `GOTRUE_SECURITY_MANUAL_LINKING_ENABLED` | |
| `[auth] minimum_password_length` | `GOTRUE_PASSWORD_MIN_LENGTH` | |
| `[auth] password_requirements` | `GOTRUE_PASSWORD_REQUIRED_CHARACTERS` | (verify) Different encoding from the CLI's keyword |
| `[auth.rate_limit] email_sent` | `GOTRUE_RATE_LIMIT_EMAIL_SENT` | |
| `[auth.rate_limit] sms_sent` | `GOTRUE_RATE_LIMIT_SMS_SENT` | |
| `[auth.rate_limit] anonymous_users` | `GOTRUE_RATE_LIMIT_ANONYMOUS_USERS` | |
| `[auth.rate_limit] token_refresh` | `GOTRUE_RATE_LIMIT_TOKEN_REFRESH` | |
| `[auth.rate_limit] sign_in_sign_ups` | `GOTRUE_RATE_LIMIT_SIGN_IN_SIGN_UPS` | |
| `[auth.rate_limit] token_verifications` | `GOTRUE_RATE_LIMIT_VERIFY` | (verify) |
| `[auth.email] enable_signup` | `GOTRUE_EXTERNAL_EMAIL_ENABLED` | |
| `[auth.email] enable_confirmations` | `GOTRUE_MAILER_AUTOCONFIRM` | Inverted: confirmations on is autoconfirm `false` |
| `[auth.email] double_confirm_changes` | `GOTRUE_MAILER_SECURE_EMAIL_CHANGE_ENABLED` | (verify) |
| `[auth.email] secure_password_change` | `GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION` | (verify) |
| `[auth.email] otp_length` | `GOTRUE_MAILER_OTP_LENGTH` | |
| `[auth.email] otp_expiry` | `GOTRUE_MAILER_OTP_EXP` | Seconds |
| `[auth.mfa] max_enrolled_factors` | `GOTRUE_MFA_MAX_ENROLLED_FACTORS` | |
| `[auth.mfa.totp] enroll_enabled` | `GOTRUE_MFA_TOTP_ENROLL_ENABLED` | |
| `[auth.mfa.totp] verify_enabled` | `GOTRUE_MFA_TOTP_VERIFY_ENABLED` | |
| `[auth.mfa.phone] enroll_enabled` / `verify_enabled` | `GOTRUE_MFA_PHONE_ENROLL_ENABLED` / `GOTRUE_MFA_PHONE_VERIFY_ENABLED` | |
| `[auth.external.apple] *` | `GOTRUE_EXTERNAL_APPLE_*` | `enabled = false` today; wire only when Apple sign-in is enabled |

## Settings that exist only in the stack

These have no `config.toml` key and are set in `homelab-infra`:

- `GOTRUE_JWT_KEYS`: the ES256 or RS256 signing key set. The backend refuses HS256, so GoTrue
  must not run on a shared `GOTRUE_JWT_SECRET` alone.
- `GOTRUE_JWT_ISSUER`: `https://supabase.williamshome.family/auth/v1`. It must equal the
  backend's `OIDC_ISSUER` exactly.
- `GOTRUE_EXTERNAL_GOOGLE_ENABLED`, `GOTRUE_EXTERNAL_GOOGLE_CLIENT_ID`,
  `GOTRUE_EXTERNAL_GOOGLE_SECRET`, `GOTRUE_EXTERNAL_GOOGLE_REDIRECT_URI`: `config.toml`
  deliberately omits `[auth.external.google]`, so Google sign-in was never in the pushed config.

## Verifying a change

1. Change the variable in `homelab-infra` and redeploy the stack per its runbook.
2. Fetch `https://supabase.williamshome.family/auth/v1/.well-known/jwks.json` from a LAN host
   and confirm it serves a signing key.
3. Sign in with a synthetic account and call `GET /api/v1/me` with the issued token.

Both hostnames are LAN-only; from outside the LAN they do not resolve.

## Related

- [ADR-032](../planning/adr/adr-032-non-prod-self-hosted-supabase.md), Amendment (2026-12-03)
- [Supabase Multi-Environment Pipeline: Operator Runbook](supabase-environments.md), which still
  describes the production leg and the pre-ADR-032 staging topology
