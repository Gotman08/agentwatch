// Formats d'affichage de la console (static/format.js) : nombres fr-FR, tokens courts, durées, tailles, coûts, heures.
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../agentwatch/console/static/format.js")).href);
// Intl fr-FR sépare les milliers par une espace fine insécable et met une insécable avant % et $US.
const plain = (text) => String(text).replace(/[  ]/g, " ");

test("integers are grouped the French way", async () => {
  const F = await load();
  assert.equal(plain(F.int(1234567)), "1 234 567");
  assert.equal(plain(F.int(12.6)), "13");
  assert.equal(F.int(null), F.DASH);
  assert.equal(F.int(""), F.DASH);
  assert.equal(F.int("abc"), F.DASH);
  assert.equal(plain(F.num(1234.56)), "1 234,6");
});

test("tokens are short with k, M and Md units and the exact value is kept apart", async () => {
  const F = await load();
  assert.equal(F.tokens(980), "980");
  assert.equal(plain(F.tokens(12345)), "12,3 k");
  assert.equal(plain(F.tokens(4_500_000)), "4,5 M");
  assert.equal(plain(F.tokens(1_200_000_000)), "1,2 Md");
  assert.equal(plain(F.tokens(250_000)), "250 k");
  assert.equal(plain(F.tokens(999_999)), "1 M", "no 1 000 k");
  assert.equal(F.tokens(undefined), F.DASH);
  assert.equal(plain(F.tokensExact(12345)), "12 345 tokens");
  assert.equal(F.tokensExact(null), "Non mesuré");
});

test("durations read like a human would say them", async () => {
  const F = await load();
  assert.equal(F.duration(340), "340 ms");
  assert.equal(F.duration(0), "0 ms");
  assert.equal(F.duration(0.4), "< 1 ms");
  assert.equal(F.duration(1234), "1,2 s");
  assert.equal(F.duration(12_400), "12 s");
  assert.equal(F.duration(72_000), "1 min 12 s");
  assert.equal(F.duration(120_000), "2 min");
  assert.equal(F.duration(2 * 3600_000 + 5 * 60_000), "2 h 05 min");
  assert.equal(F.duration(3 * 86400_000 + 4 * 3600_000), "3 j 4 h");
  assert.equal(F.duration(-5), F.DASH);
  assert.equal(F.duration(null), F.DASH);
});

test("sizes, shares, costs and ranges", async () => {
  const F = await load();
  assert.equal(F.bytes(12), "12 o");
  assert.equal(plain(F.bytes(3482)), "3,4 Ko");
  assert.equal(plain(F.bytes(5 * 1024 * 1024)), "5 Mo");
  assert.equal(plain(F.percent(0.96)), "96 %");
  assert.equal(plain(F.percent(0.005)), "0,5 %");
  assert.equal(plain(F.usd(436.876)), "436,88 $US");
  assert.equal(plain(F.usd(0.001)), "< 0,01 $US");
  assert.equal(plain(F.range(1000, 5000)), "1 k – 5 k");
  assert.equal(plain(F.range(2000, 2000)), "2 k");
  assert.equal(plain(F.range(null, 3000)), "≤ 3 k");
  assert.equal(F.range(null, null), F.DASH);
  assert.equal(plain(F.range(1500, 3000, F.duration)), "1,5 s – 3 s");
  assert.equal(F.plural(1, "appel"), "1 appel");
  assert.equal(F.plural(2, "appel"), "2 appels");
  assert.equal(F.plural(3, "aller-retour", "allers-retours"), "3 allers-retours");
});

test("nanosecond timestamps become local clock times to the millisecond", async () => {
  const F = await load();
  const ns = "1792769606492123456";
  const ms = F.toMs(ns);
  assert.ok(Math.abs(ms - 1792769606492.1235) < 0.001, "ns given as a string keep ms precision");
  assert.equal(F.toMs(1500, "ms"), 1500);
  assert.equal(F.toMs(null), null);
  const d = new Date(1792769606492);
  const hh = String(d.getHours()).padStart(2, "0"),
    mm = String(d.getMinutes()).padStart(2, "0"),
    ss = String(d.getSeconds()).padStart(2, "0");
  assert.equal(F.clock(1792769606492), `${hh}:${mm}:${ss}`);
  assert.equal(F.clockMs(1792769606492), `${hh}:${mm}:${ss},492`);
  assert.equal(F.clock(null), F.DASH);
  assert.equal(F.clockMs(1792769606492 - 1e-4), `${hh}:${mm}:${ss},492`, "float noise under a microsecond is absorbed");
});

test("ages are relative to now, then fall back to a date", async () => {
  const F = await load();
  const now = new Date(2026, 11, 7, 15, 0, 0).getTime();
  assert.equal(F.ago(now - 2000, now), "à l’instant");
  assert.equal(F.ago(now - 12_000, now), "il y a 12 s");
  assert.equal(F.ago(now - 5 * 60_000, now), "il y a 5 min");
  assert.equal(F.ago(now - 2 * 3600_000, now), "il y a 2 h");
  assert.equal(F.ago(new Date(2026, 11, 6, 14, 3).getTime(), now), "hier à 14:03");
  assert.equal(F.ago(new Date(2026, 11, 1, 9, 5).getTime(), now), "01/12 09:05");
  assert.equal(F.ago(new Date(2025, 11, 1, 9, 5).getTime(), now), "01/12/2025 09:05");
});

test("a range whose rounded ends are equal shows one value", async () => {
  const F = await load();
  assert.equal(plain(F.range(14_420_000, 14_440_000)), "14,4 M");
  assert.equal(plain(F.range(1500, 1520, F.duration)), "1,5 s");
  assert.equal(plain(F.range(14_000_000, 15_000_000)), "14 M – 15 M");
});

test("the end of a span shows the time alone on the same day, else the date", async () => {
  const F = await load();
  const start = new Date(2026, 11, 7, 9, 5).getTime();
  assert.equal(F.spanEnd(start, new Date(2026, 11, 7, 17, 42, 3).getTime()), "17:42:03");
  assert.equal(F.spanEnd(start, new Date(2026, 11, 9, 8, 1).getTime()), "09/12 08:01");
  assert.equal(F.spanEnd(start, new Date(2027, 11, 7, 9, 6).getTime()), "07/12 09:06", "same day of another year is not the same day");
  assert.equal(F.spanEnd(null, new Date(2026, 11, 7, 9, 6).getTime()), "07/12 09:06");
  assert.equal(F.spanEnd(start, null), F.DASH);
  assert.equal(F.spanLabel(start, new Date(2026, 11, 7, 17, 42, 3).getTime()), "09:05:00 → 17:42:03");
  assert.equal(F.spanLabel(start, new Date(2026, 11, 9, 8, 1).getTime()), "07/12 09:05 → 09/12 08:01");
  assert.equal(F.spanLabel(null, null), F.DASH + " → " + F.DASH);
});
