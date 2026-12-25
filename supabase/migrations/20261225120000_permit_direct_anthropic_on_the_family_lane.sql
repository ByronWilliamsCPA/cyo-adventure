-- Permit the direct Anthropic leg for family-triggered generation.
--
-- D1 (ruled 2026-08-23, `UW-C346`) kept kid- and guardian-triggered jobs off the
-- direct `anthropic` provider because the only Anthropic account available then
-- was the operator's personal SUBSCRIPTION, and serving families through one is
-- outside its terms. The owner amended the ruling on 2026-12-25: the leg now
-- bills an API key with its own credits instead. Which terms that account is on
-- is still to be confirmed before the first real family job. The amendment is
-- recorded in
-- docs/planning/generation-review-workstream-plan-2026-08-22.md section 3 and in
-- docs/planning/adr/adr-033-route-map-authoring.md.
--
-- Two changes, both keeping the database and `generation/provider.py::
-- FAMILY_LANE_PROVIDERS` in agreement:
--
-- 1. WIDEN `ck_provider_model_allowlist_enabled_family_lane` to name
--    `anthropic`. With it the permitted set equals every provider
--    `ck_provider_model_allowlist_provider` admits, so the constraint refuses
--    nothing today. It is widened rather than dropped because it is what makes a
--    provider added to the table later disabled-only until the lane rule names it
--    too, which is the direction a new billing backend should start in.
--
-- 2. ADD the three current direct-anthropic models, enabled. The two rows
--    `20260823140000` withdrew name superseded models and stay disabled; an
--    admin who wants one back can re-enable it through the API, which the
--    widened constraint now allows.
--
-- #CRITICAL: security: an ENABLED row is a pair the authoring-plan endpoint
-- accepts and the worker then bills. Nothing here checks that the deployment
-- holds a key: with ANTHROPIC_API_KEY unset, a job on one of these rows fails at
-- `build_anthropic_leg` naming the missing variable, which is the intended and
-- visible failure.
-- #VERIFY: tests/unit/test_providers.py::TestBuildAnthropicLeg.
--
-- #CRITICAL: data integrity: these rows mirror
-- `generation/allowlist.py::DEFAULT_ALLOWLIST` and the literals mirror
-- FAMILY_LANE_PROVIDERS intersected with ALLOWLIST_PROVIDERS. Both are
-- hand-synced by contract.
-- #VERIFY: tests/integration/test_allowlist_family_lane_constraint.py::
-- test_the_constraint_literals_match_the_python_lane_constants and
-- ::test_the_seeded_rows_match_the_code_side_mirror.
--
-- AUDIT GAP: the INSERT writes no provider_model_allowlist_audit row, for the
-- reason `20260818120000_retire_ollama_provider.sql` states in full: changed_by
-- is NOT NULL and foreign-keys to public.user(id), and this project has no
-- service-account user to attribute a migration-driven change to.
--
-- Idempotent: DROP ... IF EXISTS then ADD, and ON CONFLICT DO NOTHING so a
-- re-run never reverts an admin who has since renamed or disabled a row.

ALTER TABLE "public"."provider_model_allowlist"
    DROP CONSTRAINT IF EXISTS "ck_provider_model_allowlist_enabled_family_lane";

ALTER TABLE "public"."provider_model_allowlist"
    ADD CONSTRAINT "ck_provider_model_allowlist_enabled_family_lane"
    CHECK (
        "enabled" IS FALSE
        OR (("provider")::"text" = ANY ((ARRAY[
            'anthropic'::character varying,
            'modal'::character varying,
            'openrouter'::character varying
        ])::"text"[]))
    );

INSERT INTO "public"."provider_model_allowlist"
    ("id", "provider", "model_id", "enabled", "display_name")
VALUES
    (gen_random_uuid(), 'anthropic', 'claude-opus-5-6', true,
     'Claude Opus 5.6 (direct)'),
    (gen_random_uuid(), 'anthropic', 'claude-sonnet-5-6', true,
     'Claude Sonnet 5.6 (direct)'),
    (gen_random_uuid(), 'anthropic', 'claude-haiku-5-5', true,
     'Claude Haiku 5.5 (direct)')
ON CONFLICT ("provider", "model_id") DO NOTHING;
