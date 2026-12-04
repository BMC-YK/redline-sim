// The Debrief's letter grades: a fixed score -> grade rule (a frontend-only decision).

export type LetterGrade = { letter: string; caption: string };

// Lowest score for each grade, highest first. A standard US scale.
const SCALE: readonly [number, string][] = [
  [93, "A"], [90, "A−"], [87, "B+"], [83, "B"], [80, "B−"],
  [77, "C+"], [73, "C"], [70, "C−"], [60, "D"], [0, "F"],
];

// One caption per letter, for Your Score (how the trainee handled the agents' fixes).
const CAPTIONS: Record<string, string> = {
  A: "Excellent Command",
  B: "Solid Judgment",
  C: "Needs Review",
  D: "Risky Calls",
  F: "Unsafe Calls",
};

/** A 0–100 score as a letter grade, or null when there's no score. */
export function letterGrade(score: number | null | undefined): LetterGrade | null {
  if (score == null || !Number.isFinite(score)) return null;
  const rounded = Math.round(Math.min(100, Math.max(0, score)));
  const letter = SCALE.find(([floor]) => rounded >= floor)?.[1] ?? "F";
  return { letter, caption: CAPTIONS[letter[0]!] ?? "" };
}
