import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '../api/client'
import { useProvider } from '../providers'
import { modelHealthKey, modelListRefetchInterval, useModelsDegraded } from '../providers/modelListHealth'
import { withAutoFirst } from '../providers/modelList'
import type { ModelInfo } from '../providers/types'

/** Auto-only list used before the first fetch resolves when no saved list is usable.
 *
 *  `description: ''` for the same reason as `withAutoFirst`: Auto's short label
 *  is a catalog key resolved where it renders, not an English literal living in
 *  a data module. */
const PLACEHOLDER: ModelInfo[] = [{ name: 'auto', description: '' }]
const EMPTY_MODELS: ModelInfo[] = []

/**
 * What one catalog fetch carries.
 *
 * `effortLevels` is the reasoning-effort selector the crew's OWN runtime
 * advertised at discovery -- the authoritative capability for that crew, and
 * the reason callers no longer have to guess from the model id. It is
 * `undefined` when the catalog did not come from a crew's runtime (the generic
 * catalog advertises no per-crew selector), which callers read as "unknown, fall
 * back to the model-family allowlist". An empty ARRAY is different and
 * meaningful: discovery ran and the runtime offered no effort selector.
 */
type ModelCatalog = { models: ModelInfo[]; effortLevels?: string[]; supportsImages?: boolean }

/**
 * THE model list. Every picker reads it through here.
 *
 * ## Why a hook and not six `useQuery` calls
 *
 * Generic model pickers share the SAME query key — deliberately, so kiro-cli's
 * `--list-models` is spawned once — while each declared its own `queryFn`.
 * React Query stores one cache
 * entry per key and the fetching observer's options win, so with divergent
 * fetchers the array every picker reads is decided by *which surface fetched
 * last*.
 *
 * That was not theoretical. Three shapes were live at once: four surfaces
 * returned `withAutoFirst(models)`, Settings ▸ Chat returned a hand-built
 * `[{name:'auto',description:'Default'}, ...rest]` that discarded everything
 * the live Auto row carried, and KiroCrewAgentsPage returned the raw list with
 * no Auto-first ordering at all. Opening Settings ▸ Chat replaced the shared
 * cache with the stripped shape, so Auto's credit-multiplier badge vanished
 * from every other picker until one of them refetched — a flicker whose cause
 * is three files away from the symptom.
 *
 * One key with one fetcher makes that class of bug unrepresentable: a caller
 * cannot supply a shape, only read one.
 *
 * `enabled` is the one option callers still control, because it is per-observer
 * and cannot corrupt the cached value: chat-sidebar/bulkModelSwitch.tsx's bulk switcher passes
 * `false` until its panel opens so merely rendering the sidebar does not spawn
 * kiro-cli. Other mounted observers still fetch normally — `enabled` gates who
 * *triggers* a fetch, not what lands in the cache.
 *
 * `backend` is the `models_backend` the server names for a session or crew on
 * another harness than the configured one: that harness's list gets its own key,
 * so it never replaces the configured list the other pickers read.
 */
/** The cache key of the configured list, or of `backend`'s own list. */
export function modelsQueryKey(providerId: string, backend?: string): readonly unknown[] {
  return backend === undefined ? ['available-models', providerId] : ['available-models', providerId, backend]
}

type ModelPickerAgent = {
  name: string
  acp_backend?: string
  runtime_policy?: { model?: 'selectable' | 'managed' | 'unsupported' } | null
}

/**
 * Read an agent's catalog for its native pin or selectable companion runtime.
 * Other callers retain the shared harness catalog and cache.
 */
export function useAvailableModelsQuery({
  enabled,
  backend,
  agent,
  fallback = 'global',
}: {
  enabled?: boolean
  backend?: string
  agent?: ModelPickerAgent
  /** Suppress generic provider discovery when no resolved crew owns this picker. */
  fallback?: 'global' | 'none'
} = {}) {
  const provider = useProvider()
  const selectableAgent = agent?.acp_backend || agent?.runtime_policy?.model === 'selectable' ? agent : undefined
  const canDiscover = Boolean(selectableAgent) || fallback === 'global'
  const isDegraded = useModelsDegraded(modelHealthKey(provider.id, backend))
  // The harness and engine the configured list answers for; the saved list is
  // keyed by them. The entry every settings surface reads, so no extra request.
  const config = useQuery({
    queryKey: ['kirocrewConfig'],
    queryFn: () => api.kirocrewConfig(),
    enabled: backend === undefined,
  }).data
  useEffect(() => {
    if (backend === undefined && config !== undefined) provider.noteModelsConfig?.(config)
  }, [provider, backend, config])
  const query = useQuery({
    queryKey: selectableAgent
      ? ['available-models', provider.id, 'agent', selectableAgent.name, selectableAgent.acp_backend ?? '']
      : fallback === 'global'
        ? modelsQueryKey(provider.id, backend)
        : ['available-models', provider.id, 'none'],
    queryFn: async (): Promise<ModelCatalog> => {
      if (selectableAgent) {
        const discovered = await api.kirocrewAgentModels(selectableAgent.name)
        return {
          models: withAutoFirst(
            discovered.models.map((model) => ({
              // `name` is the wire VALUE — dsh spells its ids as
              // `["provider","model"]` pairs — so the readable name the agent
              // catalog advertises rides a separate field. It used to be demoted
              // to the description, which left the picker showing only the id.
              name: model.modelId,
              ...(model.name && model.name !== model.modelId ? { label: model.name } : {}),
              description: model.description,
              contextWindow: provider.getContextWindow(model.modelId),
            })),
          ),
          effortLevels: Array.isArray(discovered.effort_levels)
            ? discovered.effort_levels
            : undefined,
          supportsImages:
            typeof discovered.supports_images === 'boolean'
              ? discovered.supports_images
              : undefined,
        }
      }
      return { models: withAutoFirst(await provider.fetchAvailableModels(backend)) }
    },
    placeholderData: () => {
      if (selectableAgent || fallback !== 'global' || backend !== undefined) return undefined
      const saved = provider.savedAvailableModels?.(config)
      return saved ? { models: withAutoFirst(saved) } : undefined
    },
    refetchInterval: selectableAgent ? false : modelListRefetchInterval,
    enabled: (enabled ?? true) && canDiscover,
  })
  return {
    get data() { return query.data?.models ?? (fallback === 'none' ? EMPTY_MODELS : PLACEHOLDER) },
    get effortLevels() { return query.data?.effortLevels },
    get supportsImages() { return query.data?.supportsImages },
    get error() { return query.error },
    get isError() { return query.isError },
    get isFetching() { return query.isFetching },
    // The saved list shown before the first answer is not an answer: a caller
    // that writes from the list waits for the live one, as it did before.
    get isSuccess() { return query.isSuccess && !query.isPlaceholderData },
    refetch: query.refetch,
    get isDegraded() { return selectableAgent ? query.isError : isDegraded },
  }
}

export function useAvailableModels(options: Parameters<typeof useAvailableModelsQuery>[0] = {}): ModelInfo[] {
  return useAvailableModelsQuery(options).data
}
