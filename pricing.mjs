// LiteLLM rates, read and applied as T3 Code's usage pricing does (apps/server/src/usage/usagePricing.ts
// in pingdotgg/t3code), so a bucket priced here costs what T3 Code's Usage page says it costs.
// collect.py splits each bucket's tokens by what decides a request's price; priceBucket prices the parts.

export const LITELLM_URL =
  "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json";
export const LITELLM_API_URL =
  "https://api.github.com/repos/BerriAI/litellm/contents/model_prices_and_context_window.json?ref=main";

// collect.py's prompt-size band edges, in thousands of tokens. A context tier prices a part exactly when
// its threshold is one of these.
export const BAND_EDGES = [32, 100, 128, 200, 256, 272, 512, 1000];

const finiteNumber = (value) => (typeof value === "number" && Number.isFinite(value) ? value : null);

// Missing cache rates fall back to input pricing, and a missing 1-hour write rate to the 5-minute one.
function readTokenRates(entry, suffix, standard, outputFallback) {
  const input = finiteNumber(entry[`input_cost_per_token${suffix}`]);
  const output = finiteNumber(entry[`output_cost_per_token${suffix}`]) ?? outputFallback ?? null;
  if (input === null || output === null) return null;
  const cacheRate = (name, field, fallback = input) =>
    finiteNumber(entry[`${name}${suffix}`]) ??
    (standard !== undefined && standard.inputCostPerToken > 0
      ? (standard[field] / standard.inputCostPerToken) * input
      : fallback);
  const cacheCreationCostPerToken = cacheRate("cache_creation_input_token_cost", "cacheCreationCostPerToken");
  return {
    inputCostPerToken: input,
    outputCostPerToken: output,
    cacheReadCostPerToken: cacheRate("cache_read_input_token_cost", "cacheReadCostPerToken"),
    cacheCreationCostPerToken,
    cacheCreation1hCostPerToken: cacheRate(
      "cache_creation_input_token_cost_above_1hr",
      "cacheCreation1hCostPerToken",
      cacheCreationCostPerToken,
    ),
  };
}

const scaleTokenRates = (rates, multiple) => ({
  inputCostPerToken: rates.inputCostPerToken * multiple,
  outputCostPerToken: rates.outputCostPerToken * multiple,
  cacheReadCostPerToken: rates.cacheReadCostPerToken * multiple,
  cacheCreationCostPerToken: rates.cacheCreationCostPerToken * multiple,
  cacheCreation1hCostPerToken: rates.cacheCreation1hCostPerToken * multiple,
});

function fastMultiplier(entry) {
  const specific = entry.provider_specific_entry;
  if (typeof specific !== "object" || specific === null) return null;
  const fast = finiteNumber(specific.fast);
  return fast !== null && fast > 0 ? fast : null;
}

function readSpeedRates(entry, standard, suffix = "") {
  const multiple = fastMultiplier(entry);
  return {
    ...standard,
    fast: multiple === null ? readTokenRates(entry, `${suffix}_priority`, standard) : scaleTokenRates(standard, multiple),
    ultrafast: readTokenRates(entry, `${suffix}_ultrafast`, standard),
  };
}

const CONTEXT_TIER_INPUT_KEY = /^input_cost_per_token_above_(\d{1,7})k_tokens(?:_priority|_ultrafast)?$/;

// Fields a tier omits fall back to base rates, so a priority-only tier still prices standard requests at base.
function readContextTiers(entry, base) {
  const thresholds = new Set();
  for (const key of Object.keys(entry)) {
    const match = CONTEXT_TIER_INPUT_KEY.exec(key);
    if (match !== null) thresholds.add(match[1]);
  }
  return [...thresholds]
    .map((threshold) => {
      const suffix = `_above_${threshold}k_tokens`;
      const standard = readTokenRates(entry, suffix, base, base.outputCostPerToken) ?? base;
      return { thresholdTokens: Number(threshold) * 1000, rate: readSpeedRates(entry, standard, suffix) };
    })
    .sort((a, b) => b.thresholdTokens - a.thresholdTokens);
}

// LiteLLM prefixes for the model makers' own APIs; their price beats a cloud's or reseller's for a bare name.
const FIRST_PARTY_PROVIDERS = new Set(["anthropic", "deepseek", "gemini", "meta", "mistral", "openai", "xai"]);

/** Drops models missing input or output rates to avoid understating cost. */
export function parseRateTable(document) {
  const table = new Map();
  if (typeof document !== "object" || document === null) return table;
  for (const [name, entry] of Object.entries(document)) {
    if (typeof entry !== "object" || entry === null) continue;
    const standard = readTokenRates(entry, "");
    if (standard === null) continue;
    const key = normalizeRateKey(name);
    if (key.length === 0) continue;
    table.set(key, { ...readSpeedRates(entry, standard), contextTiers: readContextTiers(entry, standard) });
  }
  const aliasCandidates = new Map();
  for (const [key, rate] of table) {
    const slash = key.indexOf("/");
    const alias = slash === -1 ? bedrockBaseModelName(key) : bareModelName(key);
    if (alias.length === 0 || alias === key || table.has(alias)) continue;
    const firstParty = slash !== -1 && FIRST_PARTY_PROVIDERS.has(key.slice(0, slash));
    const held = aliasCandidates.get(alias);
    if (held === undefined || (firstParty && !held.firstParty)) {
      aliasCandidates.set(alias, { rate, firstParty });
    } else if (held.rate !== null && firstParty === held.firstParty) {
      aliasCandidates.set(alias, { rate: mergeAliasRate(held.rate, rate), firstParty });
    }
  }
  for (const [alias, { rate }] of aliasCandidates) if (rate !== null) table.set(alias, rate);
  return table;
}

function sameTokenRates(a, b) {
  if (a === null || b === null) return a === b;
  return (
    a.inputCostPerToken === b.inputCostPerToken &&
    a.outputCostPerToken === b.outputCostPerToken &&
    a.cacheReadCostPerToken === b.cacheReadCostPerToken &&
    a.cacheCreationCostPerToken === b.cacheCreationCostPerToken &&
    a.cacheCreation1hCostPerToken === b.cacheCreation1hCostPerToken
  );
}

// Resellers often omit speed and context tiers, so a missing tier fills from the other entry instead of conflicting.
function mergeSpeedRates(a, b) {
  const fast = a.fast ?? b.fast;
  const ultrafast = a.ultrafast ?? b.ultrafast;
  if (!sameTokenRates(a, b) || !sameTokenRates(fast, b.fast ?? fast) || !sameTokenRates(ultrafast, b.ultrafast ?? ultrafast)) {
    return null;
  }
  return { ...a, fast, ultrafast };
}

function mergeContextTiers(a, b) {
  if (a.length === 0) return b;
  if (b.length === 0) return a;
  if (a.length !== b.length) return null;
  const merged = [];
  for (const [index, tier] of a.entries()) {
    const other = b[index];
    const rate = mergeSpeedRates(tier.rate, other.rate);
    if (tier.thresholdTokens !== other.thresholdTokens || rate === null) return null;
    merged.push({ thresholdTokens: tier.thresholdTokens, rate });
  }
  return merged;
}

function mergeAliasRate(a, b) {
  const speeds = mergeSpeedRates(a, b);
  const contextTiers = mergeContextTiers(a.contextTiers, b.contextTiers);
  return speeds === null || contextTiers === null ? null : { ...speeds, contextTiers };
}

const normalizeRateKey = (model) => model.trim().toLowerCase();
const bareModelName = (key) => key.slice(key.lastIndexOf("/") + 1);
// Only Bedrock's base ID gives a bare alias; its regional (us., eu.) and GovCloud IDs carry markups.
const bedrockBaseModelName = (key) => (key.startsWith("anthropic.") ? key.slice("anthropic.".length) : key);
// Price Claude's bracketed context variants at the base tier, the only name the rate table knows.
const stripVariantSuffix = (key) => (key.includes("[") ? key.slice(0, key.indexOf("[")) : key);
// Synthetic messages are unbilled; bare family names are generation-ambiguous and remain unpriced.
const UNPRICEABLE_MODELS = new Set(["<synthetic>", "synthetic", "opus", "sonnet", "haiku", "fable"]);

const resolved = new WeakMap();
export function lookupRate(table, model) {
  let cache = resolved.get(table);
  if (cache === undefined) resolved.set(table, (cache = new Map()));
  if (!cache.has(model)) {
    const key = stripVariantSuffix(normalizeRateKey(model));
    const bare = bareModelName(key);
    cache.set(model, bare.length === 0 || UNPRICEABLE_MODELS.has(bare) ? null : (table.get(key) ?? null));
  }
  return cache.get(model);
}

/** Thresholds in the table that collect.py's bands cannot place a request against exactly. */
export function unbandedThresholds(table) {
  const found = new Set();
  for (const rate of table.values()) {
    for (const tier of rate.contextTiers) if (!BAND_EDGES.includes(tier.thresholdTokens / 1000)) found.add(tier.thresholdTokens);
  }
  return [...found].sort((a, b) => a - b);
}

// A part's band is the highest edge its prompt per model call is above, so a tier applies when the band reaches it.
function ratesAt(rate, speed, band) {
  const tier = rate.contextTiers.find((t) => band * 1000 >= t.thresholdTokens)?.rate;
  if (speed === "standard") return tier ?? rate;
  return tier?.[speed] ?? rate[speed] ?? tier ?? rate;
}

/**
 * A bucket from collect.py, priced: its cost, cache savings and cost source, as T3 Code's aggregation
 * would give for the same records. A part's own `usd` is the cost the agent reported, which wins.
 */
export function priceBucket(table, bucket) {
  let costUsd = 0, cacheSavingsUsd = 0, unpriced = 0, reported = 0;
  for (const part of bucket.parts) {
    const [uncached, cached, creation, output] = part.t;
    const rate = (part.rate === undefined ? null : lookupRate(table, part.rate)) ?? lookupRate(table, bucket.model);
    const isReported = part.usd !== undefined;
    if (isReported) reported += part.n;
    if (rate === null) {
      if (isReported) costUsd += part.usd;
      else unpriced += part.n;
      continue;
    }
    const r = ratesAt(rate, part.speed ?? "standard", part.band ?? 0);
    cacheSavingsUsd += cached * (r.inputCostPerToken - r.cacheReadCostPerToken);
    const oneHour = Math.min(part.c1h ?? 0, creation);
    costUsd += isReported
      ? part.usd
      : uncached * r.inputCostPerToken +
        cached * r.cacheReadCostPerToken +
        (creation - oneHour) * r.cacheCreationCostPerToken +
        oneHour * r.cacheCreation1hCostPerToken +
        output * r.outputCostPerToken;
  }
  const costSource = unpriced === bucket.records ? "unpriced" : reported === bucket.records ? "providerReported" : "modelPriced";
  return { costUsd, cacheSavingsUsd, costSource };
}

/** LiteLLM's table: from a file when given (for comparisons), else fetched as T3 Code fetches it. */
export async function loadRates(file) {
  const { readFileSync } = await import("node:fs");
  if (file) {
    const saved = JSON.parse(readFileSync(file, "utf8"));
    // T3 Code's own cache wraps the table as { fetchedAtMs, document }.
    const document = saved.document ?? saved;
    return { table: parseRateTable(document), fetchedAt: saved.fetchedAtMs ? new Date(saved.fetchedAtMs).toISOString() : null };
  }
  for (const [url, accept] of [[LITELLM_URL, "application/json"], [LITELLM_API_URL, "application/vnd.github.raw+json"]]) {
    try {
      const response = await fetch(url, { headers: { accept }, signal: AbortSignal.timeout(30_000) });
      if (!response.ok) continue;
      const table = parseRateTable(await response.json());
      if (table.size > 0) return { table, fetchedAt: new Date().toISOString() };
    } catch {}
  }
  throw new Error("could not fetch LiteLLM's rate table");
}
