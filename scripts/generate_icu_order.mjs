// Generate src/libris/icu_order.py: the order ICU puts characters in, as
// JavaScript's `localeCompare` sorts them in Obsidian.
//
// Libris sorts a Book Note's lists the way OSK's Obsidian linter will, so a
// note it writes is one the linter leaves alone (ADR 0038, #244). The linter
// sorts with `localeCompare`, which is ICU; Python has no ICU without a
// native dependency, so the order is read out of ICU here and written down.
//
// Run from the repo root, with any recent Node (it carries full ICU):
//     node scripts/generate_icu_order.mjs
// then `uv run ruff format src/libris/icu_order.py`. Rerunning on the same
// Node gives the same file, so a diff after a rerun is ICU changing.
import { writeFileSync } from "node:fs";

// The blocks a book's categories, tags, aliases and titles plausibly draw on.
// A character outside them still sorts, by a coarser rule in note_format.
const RANGES = [
  [0x20, 0x7e], // ASCII
  [0xa0, 0x24f], // Latin-1 Supplement, Latin Extended-A and -B
  [0x370, 0x3ff], // Greek
  [0x400, 0x4ff], // Cyrillic
  [0x2010, 0x205e], // General Punctuation
  [0x20a0, 0x20c0], // Currency Symbols
  [0x2100, 0x218b], // Letterlike Symbols, Number Forms
  [0x2190, 0x21ff], // Arrows
  [0x2200, 0x22ff], // Mathematical Operators
  [0x2460, 0x24ff], // Enclosed Alphanumerics
  [0x2500, 0x27bf], // Box Drawing through Dingbats
];

const base = new Intl.Collator("en", { sensitivity: "base" });
const full = new Intl.Collator("en");

const chars = [];
for (const [from, to] of RANGES) {
  for (let cp = from; cp <= to; cp++) {
    const ch = String.fromCodePoint(cp);
    if (/[\p{M}\p{C}]/u.test(ch)) continue; // marks are read as accents; controls never sort
    if (ch.normalize("NFD") !== ch) continue; // decomposes: its base letter is listed
    if (ch.toLowerCase() !== ch) continue; // Libris looks characters up lowercased
    chars.push(ch);
  }
}

// A character ICU reads as two letters (ß as "ss", æ as "ae") sorts as them.
const alnum = "0123456789abcdefghijklmnopqrstuvwxyz";
const pairs = [];
for (const a of alnum) for (const b of alnum) pairs.push(a + b);
const expansions = {};
const single = [];
for (const ch of chars) {
  const pair = /[\p{L}\p{N}]/u.test(ch) ? pairs.find((p) => base.compare(ch, p) === 0) : undefined;
  // Kept with its accents where it has them: ǆ is d and ž, not d and z.
  const spelled = ch.normalize("NFKD").toLowerCase();
  if (pair) expansions[ch] = [...spelled].length > 1 && base.compare(spelled, pair) === 0 ? spelled : pair;
  else single.push(ch);
}
// Whether ICU tells an expansion from its letters as it does an accent (ß
// from ss) or only as it does case (ǳ from dz).
const accent = new Intl.Collator("en", { sensitivity: "accent" });
const accentedExpansions = Object.keys(expansions).filter(
  (ch) => accent.compare(ch, expansions[ch]) !== 0,
);

single.sort((a, b) => base.compare(a, b) || full.compare(a, b));
const groups = [];
for (const ch of single) {
  const last = groups[groups.length - 1];
  if (last && base.compare(last[0], ch) === 0) last.push(ch);
  else groups.push([ch]);
}

// Combining marks in the order ICU ranks them as accents: é before è, though
// U+0300 (grave) comes before U+0301 (acute) by code point.
const MARK_RANGES = [
  [0x300, 0x36f], // Combining Diacritical Marks
  [0x1ab0, 0x1aff], // Combining Diacritical Marks Extended
  [0x1dc0, 0x1dff], // Combining Diacritical Marks Supplement
  [0x20d0, 0x20ff], // Combining Diacritical Marks for Symbols
  [0xfe20, 0xfe2f], // Combining Half Marks
];
const marks = [];
for (const [from, to] of MARK_RANGES) {
  for (let cp = from; cp <= to; cp++) {
    const ch = String.fromCodePoint(cp);
    if (/\p{M}/u.test(ch)) marks.push(ch);
  }
}
marks.sort((a, b) => accent.compare("a" + a, "a" + b) || full.compare("a" + a, "a" + b));

// A character that ties with its group's first at the primary level (ø with
// o, ’ with ') differs from it the way an accent does, so it is placed among
// the accents: as one of them if ICU ranks it equal, else between two. The
// mark at index i weighs 100 * (2i + 2); a gap between marks takes the odd
// hundreds, and the variants that share one gap are numbered within it in
// the order ICU puts them (‘ before ’).
const variants = {};
for (const group of groups) {
  const gaps = new Map();
  for (const ch of group.slice(1)) {
    const before = marks.filter((m) => accent.compare(group[0] + m, ch) < 0).length;
    const equal = marks[before] !== undefined && accent.compare(group[0] + marks[before], ch) === 0;
    if (equal) variants[ch] = 100 * (2 * before + 2);
    else gaps.set(before, [...(gaps.get(before) ?? []), ch]);
  }
  for (const [before, members] of gaps) {
    members.sort((a, b) => accent.compare(a, b) || full.compare(a, b));
    let sub = 0;
    members.forEach((ch, i) => {
      if (i > 0 && accent.compare(members[i - 1], ch) !== 0) sub++;
      variants[ch] = 100 * (2 * before + 1) + sub;
    });
  }
}

const literal = (text) =>
  '"' +
  [...text]
    .map((ch) =>
      ch === '"' || ch === "\\"
        ? "\\" + ch
        : /[\p{L}\p{N}\p{P}\p{S}]/u.test(ch)
          ? ch
          : "\\u" + ch.codePointAt(0).toString(16).padStart(4, "0"),
    )
    .join("") +
  '"';

const out = `"""The order ICU puts characters in, read out of ICU itself.

GENERATED by scripts/generate_icu_order.mjs on Node ${process.versions.node}
(ICU ${process.versions.icu}). Do not edit by hand: rerun the script.

GROUPS runs from first to last. The characters in one group tie at ICU's
primary level - they differ only by accent, case or variant, which ICU looks
at once a whole string has tied. Letters are listed lowercase and without
accents; EXPANSIONS are the characters ICU reads as two (ß as "ss"), and
which sort just after those two - by an accent's weight for the
ACCENTED_EXPANSIONS (ß after ss), by a case's for the rest (ǳ after dz). MARKS are the combining accents, in the
order ICU ranks them: the one at index i weighs 100 * (2i + 2). VARIANTS weigh the
characters that are not their group's first (ø, ’) on that same scale.
"""

GROUPS: tuple[str, ...] = (
${groups.map((g) => `    ${literal(g.join(""))},`).join("\n")}
)

EXPANSIONS: dict[str, str] = {
${Object.entries(expansions)
  .map(([ch, pair]) => `    ${literal(ch)}: ${literal(pair)},`)
  .join("\n")}
}

ACCENTED_EXPANSIONS: frozenset[str] = frozenset({
${accentedExpansions.map((ch) => `    ${literal(ch)},`).join("\n")}
})

VARIANTS: dict[str, int] = {
${Object.entries(variants)
  .map(([ch, weight]) => `    ${literal(ch)}: ${weight},`)
  .join("\n")}
}

MARKS: str = (
${marks.map((m) => `    "\\u${m.codePointAt(0).toString(16).padStart(4, "0")}"`).join("\n")}
)
`;
writeFileSync(new URL("../src/libris/icu_order.py", import.meta.url), out, "utf8");
console.log(`${groups.length} groups, ${Object.keys(expansions).length} expansions`);
