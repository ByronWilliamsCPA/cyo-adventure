import { useMemo, useState } from 'react'

import { Button } from '@ds/components/Button'
import { Dialog } from '@ds/components/Dialog'
import { ErrorBanner } from '@ds/components/ErrorBanner'
import { classifyApiError } from '../hooks/classifyApiError'
import type { StoryRequestView } from '../guardian/storyRequestQueueApi'
import type { AllowlistView, AuthoringPlanRequest } from '../client/types.gen'

type Method = AuthoringPlanRequest['method']
type Mechanism = AuthoringPlanRequest['mechanism']

// Mirrors the backend's SKILL_MECHANISM_MODELS
// (story_requests/authoring_plan.py) exactly: the only Claude Code session
// models valid when mechanism='skill'. A free-text prep_model here would
// otherwise 422 with a confusing "not a recognized Claude Code session
// model" error (found live against a real backend, 2026-07-16) since this
// constraint doesn't apply to mechanism='automated_provider', where
// prep_model stays free text.
// #VERIFY: keep in sync by hand if authoring_plan.py's list changes; no
// automated check ties the two together (same caveat as the backend list).
const SKILL_MECHANISM_MODELS = [
  'sonnet',
  'opus',
  'fable',
  'haiku',
  'claude-sonnet-5',
  'claude-opus-4-8',
  'claude-fable-5',
  'claude-haiku-4-5-20251001',
] as const

type ProviderName = NonNullable<AuthoringPlanRequest['provider']>

/**
 * One provider/model pair, picked from the enabled allowlist rows. Changing the
 * provider clears the model, since no model id is valid for two providers.
 */
function AllowlistedPair({
  labels,
  rows,
  provider,
  model,
  emptyOption,
  onChange,
}: {
  labels: { provider: string; model: string }
  rows: AllowlistView[]
  provider: string
  model: string
  emptyOption: string
  onChange: (provider: string, model: string) => void
}) {
  const providers = Array.from(new Set(rows.map((r) => r.provider)))
  const models = rows.filter((r) => r.provider === provider)
  return (
    <>
      <label>
        {labels.provider}
        <select value={provider} onChange={(e) => onChange(e.target.value, '')}>
          <option value="">{emptyOption}</option>
          {providers.map((p) => (
            <option key={p} value={p}>
              {p}
            </option>
          ))}
        </select>
      </label>
      <label>
        {labels.model}
        <select
          value={model}
          onChange={(e) => onChange(provider, e.target.value)}
          disabled={provider.length === 0}
        >
          <option value="">Choose…</option>
          {models.map((row) => (
            <option key={row.id} value={row.model_id}>
              {row.display_name ?? row.model_id}
            </option>
          ))}
        </select>
      </label>
      {provider.length > 0 && models.length === 0 ? (
        <p className="authoring-plan-form__hint">
          No enabled allowlist entries for {provider}. Add one on the provider allowlist page first.
        </p>
      ) : null}
    </>
  )
}

interface AuthoringPlanDialogProps {
  request: StoryRequestView
  allowlistRows: AllowlistView[]
  onSubmit: (body: AuthoringPlanRequest) => Promise<void>
  onClose: () => void
}

/**
 * The admin's choice of authoring method/mechanism/model for one approved
 * story request (POST /story-requests/{id}/authoring-plan). Shows the
 * request's already-locked-in age_band/length/narrative_style (set earlier,
 * at request-approval time, by StoryRequestQueue) as read-only context; this
 * dialog only picks HOW the story gets written, not those fields.
 *
 * `route_map` (ADR-030) plans a new story on a skeleton's bare layout. It asks
 * for the model that plans and checks, and optionally for a second one that
 * writes the pages. It has no prep step, so `prep_model` is sent as the planning
 * model rather than asked for.
 *
 * `review_stage1_model`/`review_stage2_model` (optional Stage 1/2 model
 * overrides, skeleton_fill only) are deliberately not exposed here: they're
 * optional fine-tuning knobs with sensible server-side defaults, and adding
 * every override would make this form unusable for its common case. An admin
 * who needs them can still call the API directly; this is a v1 admin UI, not
 * full API parity.
 */
export function AuthoringPlanDialog({
  request,
  allowlistRows,
  onSubmit,
  onClose,
}: AuthoringPlanDialogProps) {
  const [method, setMethod] = useState<Method>('skeleton_fill')
  const [mechanism, setMechanism] = useState<Mechanism>('skill')
  const [prepModel, setPrepModel] = useState<string>(SKILL_MECHANISM_MODELS[0])
  const [provider, setProvider] = useState('')
  const [modelId, setModelId] = useState('')
  const [proseProvider, setProseProvider] = useState('')
  const [proseModel, setProseModel] = useState('')
  const [skeletonSlug, setSkeletonSlug] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)

  const isRouteMap = method === 'route_map'
  const enabledRows = useMemo(() => allowlistRows.filter((r) => r.enabled), [allowlistRows])

  // Only skeleton_fill can be done by a person running the skill (the backend
  // rejects any other method + skill at the schema boundary); switching to
  // another method while mechanism='skill' is selected must move the
  // mechanism forward too, or Save would submit an always-422 combination.
  function selectMethod(next: Method) {
    setMethod(next)
    if (next !== 'skeleton_fill' && mechanism === 'skill') {
      selectMechanism('automated_provider')
    }
  }

  // prep_model's valid values depend on which mechanism owns it (see the
  // SKILL_MECHANISM_MODELS comment above): reset to a value that's actually
  // valid for the new mechanism rather than carrying over one that would
  // 422 (a skill alias is meaningless as an automated_provider prep_model
  // sentinel, and an arbitrary free-text value is invalid for skill).
  function selectMechanism(next: Mechanism) {
    setMechanism(next)
    setPrepModel(next === 'skill' ? SKILL_MECHANISM_MODELS[0] : '')
  }

  async function save() {
    setSubmitting(true)
    setErrorMsg(null)
    try {
      const body: AuthoringPlanRequest = {
        method,
        mechanism,
        prep_model: isRouteMap ? modelId : prepModel.trim(),
        ...(mechanism === 'automated_provider'
          ? { provider: provider as ProviderName, model: modelId }
          : {}),
        ...(isRouteMap && proseProvider.length > 0
          ? { prose_provider: proseProvider as ProviderName, prose_model: proseModel }
          : {}),
        ...(method !== 'fresh_generation' && skeletonSlug.trim().length > 0
          ? { skeleton_slug: skeletonSlug.trim() }
          : {}),
      }
      await onSubmit(body)
      onClose()
    } catch (err) {
      console.error('authoring plan create failed', err)
      setErrorMsg(
        classifyApiError(err, {
          transient:
            'We could not create the authoring plan. Check the model choice and try again.',
          validation:
            'We could not create the authoring plan. Check the model choice and try again.',
        }).message
      )
      setSubmitting(false)
    }
  }

  const prepModelValid = isRouteMap || prepModel.trim().length > 0
  const automatedValid =
    mechanism !== 'automated_provider' || (provider.length > 0 && modelId.length > 0)
  const proseValid = !isRouteMap || proseProvider.length === 0 || proseModel.length > 0
  const valid = prepModelValid && automatedValid && proseValid && !submitting

  return (
    <Dialog
      title={`Build authoring plan: ${request.request_text ?? 'this request'}`}
      onClose={onClose}
      actions={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button onClick={() => void save()} disabled={!valid}>
            Create plan
          </Button>
        </>
      }
    >
      <form
        className="authoring-plan-form"
        onSubmit={(e) => {
          e.preventDefault()
          if (valid) void save()
        }}
      >
        {errorMsg ? (
          <ErrorBanner className="authoring-plan-form__error">{errorMsg}</ErrorBanner>
        ) : null}
        <dl className="authoring-plan-form__context">
          <dt>Age band</dt>
          <dd>{request.age_band}</dd>
          <dt>Length</dt>
          <dd>{request.length ?? 'not set'}</dd>
          <dt>Style</dt>
          <dd>{request.narrative_style}</dd>
        </dl>
        <fieldset>
          <legend>Method</legend>
          <label>
            <input
              type="radio"
              name="method"
              checked={method === 'skeleton_fill'}
              onChange={() => selectMethod('skeleton_fill')}
            />
            Fill an existing skeleton
          </label>
          <label>
            <input
              type="radio"
              name="method"
              checked={isRouteMap}
              onChange={() => selectMethod('route_map')}
            />
            New story on a route map
          </label>
          <label>
            <input
              type="radio"
              name="method"
              checked={method === 'fresh_generation'}
              onChange={() => selectMethod('fresh_generation')}
            />
            Fresh generation
          </label>
          {isRouteMap ? (
            <p className="authoring-plan-form__hint">
              Keeps only where a skeleton&apos;s pages lead and how much each choice matters. The
              story itself is planned from scratch, and each route is checked before you see it.
            </p>
          ) : null}
        </fieldset>
        <fieldset>
          <legend>Mechanism</legend>
          <label>
            <input
              type="radio"
              name="mechanism"
              checked={mechanism === 'skill'}
              disabled={method !== 'skeleton_fill'}
              onChange={() => selectMechanism('skill')}
            />
            Human runs the cyo-author skill
          </label>
          <label>
            <input
              type="radio"
              name="mechanism"
              checked={mechanism === 'automated_provider'}
              onChange={() => selectMechanism('automated_provider')}
            />
            Automated provider
          </label>
        </fieldset>
        {isRouteMap ? null : mechanism === 'skill' ? (
          <label>
            Prep model
            <select value={prepModel} onChange={(e) => setPrepModel(e.target.value)}>
              {SKILL_MECHANISM_MODELS.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <label>
            Prep model
            <input
              type="text"
              value={prepModel}
              onChange={(e) => setPrepModel(e.target.value)}
              required
            />
          </label>
        )}
        {mechanism === 'automated_provider' ? (
          <AllowlistedPair
            labels={
              isRouteMap
                ? { provider: 'Planning provider', model: 'Planning model' }
                : { provider: 'Provider', model: 'Model' }
            }
            rows={enabledRows}
            provider={provider}
            model={modelId}
            emptyOption="Choose…"
            onChange={(nextProvider, nextModel) => {
              setProvider(nextProvider)
              setModelId(nextModel)
            }}
          />
        ) : null}
        {isRouteMap ? (
          <>
            <p className="authoring-plan-form__hint">
              The planning model invents the story and checks every route, so it matters most. Pick
              the strongest one you have. A lighter model can write the pages from its plan.
            </p>
            <AllowlistedPair
              labels={{ provider: 'Writing provider (optional)', model: 'Writing model' }}
              rows={enabledRows}
              provider={proseProvider}
              model={proseModel}
              emptyOption="Same as planning"
              onChange={(nextProvider, nextModel) => {
                setProseProvider(nextProvider)
                setProseModel(nextModel)
              }}
            />
          </>
        ) : null}
        {method !== 'fresh_generation' ? (
          <label>
            {isRouteMap ? 'Route map from skeleton (optional)' : 'Skeleton override (optional)'}
            <input
              type="text"
              value={skeletonSlug}
              onChange={(e) => setSkeletonSlug(e.target.value)}
              placeholder="Leave blank to auto-match"
            />
          </label>
        ) : null}
      </form>
    </Dialog>
  )
}
