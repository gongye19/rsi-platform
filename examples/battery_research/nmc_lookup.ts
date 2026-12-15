import { Database } from "bun:sqlite";
import { tool } from "@opencode-ai/plugin";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

type Measurement = Record<string, string>;

const pageSize = 16;

function rate(value: string | undefined): number | undefined {
  if (!value) return;
  const match = value.trim().match(/^(?:(\d+(?:\.\d+)?)(?:\/(\d+(?:\.\d+)?))?\s*C?|C\/(\d+(?:\.\d+)?))$/i);
  if (!match) return;
  return match[3] ? 1 / Number(match[3]) : Number(match[1]) / Number(match[2] || 1);
}

function number(value?: string): number | undefined {
  return value && /^-?\d+(?:\.\d+)?$/.test(value) ? Number(value) : undefined;
}

function matchNumber(wanted: number | undefined, actual: number | undefined, weight: number, tolerance = 0): number {
  if (wanted === undefined || actual === undefined) return 0;
  return Math.abs(wanted - actual) <= tolerance ? weight : -weight;
}

function matchText(wanted: string | undefined, actual: string | undefined, weight: number): number {
  if (!wanted || !actual || actual === "not_reported") return 0;
  return wanted === actual ? weight : -weight;
}

function claimConditions(claim: string) {
  const test = claim.match(/(?:\bat|\bor at|\brun at)\s+((?:\d+(?:\.\d+)?(?:\/\d+(?:\.\d+)?)?\s*C\b|C\/\d+(?:\.\d+)?\b))/i);
  const cycle = claim.match(/\b([\d,]+)(?:st|nd|rd|th)?\s+cycles?\b/i);
  const discharge = claim.match(/\b(first|second|third|fourth|fifth)\s+(?:discharge|charge)\b/i);
  const ordinal = ["first", "second", "third", "fourth", "fifth"].indexOf(discharge?.[1]?.toLowerCase() ?? "");
  const temperatureRange = claim.match(/(-?\d+(?:\.\d+)?)\s*(?:to|[–-])\s*(-?\d+(?:\.\d+)?)\s*°\s*C/i);
  const temperaturePoint = claim.match(/(-?\d+(?:\.\d+)?)\s*°\s*C/i);
  const lower = number(temperatureRange?.[1]) ?? number(temperaturePoint?.[1]);
  const upper = number(temperatureRange?.[2]) ?? lower;
  const capacity = claim.match(/\b(discharge|charge)[-\s]+capacity\b/i)?.[1]?.toLowerCase();
  const cell = claim.match(/\b(half|full) cell\b/i)?.[0]?.toLowerCase();
  const liAlloy = /\b(?:lithium[- ]indium|Li[- ]?In)\s+alloy\b/i.test(claim);
  const lithiumMetal = /\b(?:Li|lithium)(?:[- ]metal)?\s+half cell\b|\blithium[- ]metal negative electrode\b/i.test(claim);
  const electrode = liAlloy ? "li-in" : lithiumMetal ? "li"
    : /graphite negative electrode/i.test(claim) ? "graphite"
    : /silicon-containing negative electrode/i.test(claim) ? "silicon" : undefined;
  const electrolyte = /\bgel polymer electrolyte\b/i.test(claim) ? "gel"
    : /\bsolid electrolyte\b|all-solid-state/i.test(claim) ? "solid"
    : /\bliquid electrolyte\b/i.test(claim) ? "liquid" : undefined;
  return {
    rate: rate(test?.[1]),
    cycle: cycle ? Number(cycle[1].replaceAll(",", "")) : ordinal >= 0 ? ordinal + 1 : undefined,
    cutoff: number(claim.match(/\b(\d+(?:\.\d+)?)\s*V\s+upper cutoff\b/i)?.[1]),
    versusLi: /upper cutoff versus Li/i.test(claim),
    temperature: lower === undefined || upper === undefined ? undefined : { lower, upper },
    ambient: /room[- ]temperature/i.test(claim),
    capacity,
    cell,
    electrode,
    electrolyte,
  };
}

function conditionScore(wanted: ReturnType<typeof claimConditions>, row: Measurement): number {
  const cycle = number(row.cycle_n) ?? (row.cycle_context === "first_cycle" ? 1 : undefined);
  const cutoff = number(wanted.versusLi ? row.voltage_upper_vs_Li_V : row.voltage_window_upper_V);
  const temp = number(row.operating_temperature_C);
  const ambient = /(?:room|ambient) temperature/i.test(row.operating_temperature_raw ?? "");
  let temperatureScore = 0;
  if (wanted.temperature && temp !== undefined) {
    temperatureScore = temp >= wanted.temperature.lower && temp <= wanted.temperature.upper ? 6 : -6;
  } else if (ambient && (wanted.ambient || (wanted.temperature && wanted.temperature.lower >= 20 && wanted.temperature.upper <= 31))) {
    temperatureScore = 2;
  }
  const electrodeText = row.counter_electrode ?? "";
  const electrode = /\b(?:Li[- ]?In|lithium[- ]indium)\b/i.test(electrodeText) ? "li-in"
    : /\b(?:Li(?:thium)?[- ]metal|Li foil)\b/i.test(electrodeText) ? "li"
    : /graphite/i.test(electrodeText) ? "graphite"
    : /silicon|\bSi\b/i.test(electrodeText) ? "silicon" : undefined;
  const composition = [row.electrolyte, row.electrolyte_solvent, row.electrolyte_composition_raw].join(" ");
  const electrolyte = /gel|polymeri[sz]/i.test(composition) ? "gel"
    : /\bSE\b|solid electrolyte|Li6PS5Cl|LLZO|Li3InCl6/i.test(composition) ? "solid"
    : /carbonate|LiPF6|\b(?:EC|EMC|DMC|DEC)\b/i.test(composition) ? "liquid" : undefined;
  return matchNumber(wanted.rate, rate(row.c_rate), 14, (wanted.rate ?? 0) * 0.025)
    + matchNumber(wanted.cycle, cycle, 14)
    + matchNumber(wanted.cutoff, cutoff, 11, 0.001)
    + matchText(wanted.capacity, row.capacity_type, 8)
    + matchText(wanted.cell, row.cell_type, 8)
    + matchText(wanted.electrode, electrode, 8)
    + matchText(wanted.electrolyte, electrolyte, 5)
    + temperatureScore;
}

export function rankedMeasurements(database: Database, topic: string, claim: string, query: string): Measurement[] {
  const lexical = database.query(
    "SELECT f.record_id FROM measurement_fts AS f JOIN measurements AS m ON m.id = f.record_id " +
    "JOIN collections AS p ON p.doi = m.doi WHERE measurement_fts MATCH ? AND p.name = ? ORDER BY rank, m.id",
  ).all(query, topic) as { record_id: string }[];
  const termRanks = new Map(lexical.map((row, index) => [row.record_id, index]));
  const rows = database.query(
    "SELECT m.payload FROM measurements AS m JOIN collections AS p ON p.doi = m.doi WHERE p.name = ?",
  ).all(topic) as { payload: string }[];
  const conditions = claimConditions(claim);
  return rows.map(row => {
    const record = JSON.parse(row.payload) as Measurement;
    return { record, score: conditionScore(conditions, record), rank: termRanks.get(record.record_id) ?? Infinity };
  })
    .sort((a, b) => b.score - a.score || a.rank - b.rank || a.record.record_id.localeCompare(b.record.record_id))
    .map(row => row.record);
}

export default tool({
  description: "Find NMC measurements ranked by test conditions in the claim's assigned papers. Use the next page if key evidence is missing.",
  args: { page: tool.schema.number().int().min(1).optional().describe("Result page, defaults to 1") },
  async execute({ page = 1 }, context) {
    const input = JSON.parse(await readFile(join(context.directory, "research-context.json"), "utf8"));
    const database = new Database(input.database, { readonly: true });
    try {
      const rows = rankedMeasurements(database, input.topic, input.claim, input.query);
      const end = page * pageSize;
      return JSON.stringify({
        database_revision: input.database_revision,
        page,
        next_page: end < rows.length ? page + 1 : null,
        records: rows.slice(end - pageSize, end),
      });
    } finally {
      database.close();
    }
  },
});
