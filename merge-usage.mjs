// Builds site/data/usage.json, which the page reads, from the machines' files, site/data/hosts/*.json.
// Each machine writes only its own file, so machines never conflict; the Pages workflow runs this.
// collect.py records tokens, split by what decides their price; this prices them with LiteLLM's table,
// fetched now, as T3 Code's Usage page does. Buckets from the T3-based exporter carry their own cost.
// site/data/archive.json is the frozen history from the earlier collector, which covered machines that
// no longer export. It owns every day up to its untilDay; the machines' files own the days after.
//
//   node merge-usage.mjs                    # fetches LiteLLM's table
//   node merge-usage.mjs --rates FILE       # prices with a saved table instead
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { loadRates, priceBucket, unbandedThresholds } from "./pricing.mjs";

const here = import.meta.dirname;
const ratesArg = process.argv.indexOf("--rates");
const { table, fetchedAt } = await loadRates(ratesArg === -1 ? undefined : process.argv[ratesArg + 1]);
const unbanded = unbandedThresholds(table);
if (unbanded.length > 0) {
  console.warn(`LiteLLM prices context tiers above ${unbanded.join(", ")} tokens, which collect.py's BAND_EDGES lack; add them there and in pricing.mjs`);
}

const dir = join(here, "site/data/hosts");
const hosts = readdirSync(dir).filter((f) => f.endsWith(".json")).sort()
  .map((f) => ({ key: basename(f, ".json"), ...JSON.parse(readFileSync(join(dir, f), "utf8")) }));
const zones = new Set(hosts.map((h) => h.timeZone));
if (zones.size > 1) throw new Error(`machines bucket days in different zones: ${[...zones].join(", ")}`);

const archivePath = join(here, "site/data/archive.json");
const archive = existsSync(archivePath) ? JSON.parse(readFileSync(archivePath, "utf8")) : { untilDay: "", buckets: [] };

const buckets = [];
const row = (b, machine, priced) => ({
  day: b.day, provider: b.provider, model: b.model, machine,
  totals: b.totals, costUsd: priced.costUsd, cacheSavingsUsd: priced.cacheSavingsUsd,
  costSource: priced.costSource, records: b.records, sessions: b.sessions,
});
for (const b of archive.buckets) if (b.day <= archive.untilDay) buckets.push(row(b, null, b));
const machines = [];
for (const host of hosts) {
  const days = [];
  for (const b of host.buckets) {
    if (b.day <= archive.untilDay) continue;
    buckets.push(row(b, host.key, b.parts ? priceBucket(table, b) : b));
    days.push(b.day);
  }
  days.sort();
  machines.push({ key: host.key, alias: host.alias ?? null, updatedAt: host.updatedAt, firstDay: days[0] ?? null, lastDay: days.at(-1) ?? null });
}
buckets.sort((a, b) => a.day.localeCompare(b.day) || a.provider.localeCompare(b.provider) ||
  a.model.localeCompare(b.model) || String(a.machine).localeCompare(String(b.machine)));

const updatedAt = hosts.map((h) => h.updatedAt).filter(Boolean).sort().at(-1);
writeFileSync(
  join(here, "site/data/usage.json"),
  JSON.stringify({
    updatedAt, timeZone: [...zones][0], pricingFetchedAt: fetchedAt,
    archivedUntil: archive.untilDay || null, archiveMachines: archive.machines ?? null,
    machines, buckets,
  }) + "\n",
);
console.log(`${hosts.length} machine(s), ${buckets.length} buckets, ${table.size} priced models`);
