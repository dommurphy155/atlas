/* Shared model-catalogue logic for the Models page and the in-chat
   picker, so both tell the same story about the active model. */

export type CatalogueModel = {
  id: string;
  name: string;
  provider: string;
  context: string;
  tasks: string[];
  prompt_price: number;
  completion_price: number;
  is_free: boolean;
  score_hint: number;
  /** True for the synthetic row injected when the active model is not
      in the fetched catalogue (free filter, provider list, stale cache). */
  pinnedActive?: boolean;
};

export const SCORE_EXPLAIN =
  "Popularity signal only (0–1): how high the model sits in the " +
  "provider's own catalogue ranking. It is a tie-breaker in Atlas's " +
  "ordering, not a quality or benchmark score. “—” means the provider " +
  "publishes no signal (NVIDIA / Kilo), not that the model is bad.";

export function scoreLabel(score: number | null | undefined): string {
  if (!score || score <= 0) return "—";
  return score.toFixed(2);
}

/**
 * The active model must always be visible + marked in its provider's
 * catalogue. If the fetched/filtered list lacks it, pin a synthetic
 * row at the top saying so, instead of the critic-found state where
 * the running model appeared nowhere. A search that doesn't match the
 * active id does not force it in.
 */
export function withActivePinned(
  models: CatalogueModel[],
  opts: {
    activeId?: string;
    activeProvider?: string;
    provider: string;
    query?: string;
  },
): CatalogueModel[] {
  const { activeId, activeProvider, provider, query = "" } = opts;
  if (!activeId || provider !== activeProvider) return models;
  if (models.some((m) => m.id === activeId)) return models;
  const q = query.trim().toLowerCase();
  if (q && !activeId.toLowerCase().includes(q)) return models;
  const pinned: CatalogueModel = {
    id: activeId,
    name: "Currently active — not in this catalogue list (free filter or provider catalogue)",
    provider,
    context: "—",
    tasks: [],
    prompt_price: 0,
    completion_price: 0,
    is_free: activeId.endsWith(":free"),
    score_hint: 0,
    pinnedActive: true,
  };
  return [pinned, ...models];
}

/** Catalogue is ranked best-first server-side; the top real row is the
    recommendation. Never recommend the pinned synthetic active row. */
export function recommendedId(models: CatalogueModel[]): string {
  return models.find((m) => !m.pinnedActive)?.id || "";
}
