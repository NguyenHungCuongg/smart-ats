import { createTranslator } from "next-intl";
import { expect, test } from "vitest";

import { CATALOGS } from "../../i18n/messages";
import {
  type RediscoveryCandidate,
  formatSimilarity,
  rediscoveryAddError,
  rediscoveryLoadError,
  toggleAllSelection,
  toggleSelection,
} from "./rediscovery";

const tEn = createTranslator({ locale: "en", messages: CATALOGS.en, namespace: "rediscovery" });
const tVi = createTranslator({ locale: "vi", messages: CATALOGS.vi, namespace: "rediscovery" });

const sampleCandidates: RediscoveryCandidate[] = [
  {
    candidate_id: "c-1",
    full_name: "Nguyễn Văn An",
    email: "an@example.com",
    cv_document_id: "cv-1",
    file_name: "an.pdf",
    last_activity_at: "2026-11-20T00:00:00Z",
    similarity: 0.9123,
  },
  {
    candidate_id: "c-2",
    full_name: "Trần Thị Bình",
    email: null,
    cv_document_id: "cv-2",
    file_name: "binh.docx",
    last_activity_at: "2026-11-18T00:00:00Z",
    similarity: 0.78,
  },
];

test("formats cosine similarity as locale-aware percentage and clamps out-of-range values", () => {
  expect(formatSimilarity(0.9123, "en")).toBe("91.2%");
  expect(formatSimilarity(0.9123, "vi")).toBe("91,2%");
  expect(formatSimilarity(-0.1, "en")).toBe("0%");
  expect(formatSimilarity(1.2, "en")).toBe("100%");
});

test("maps load and add HTTP error statuses to localized catalog messages", () => {
  expect(rediscoveryLoadError(tEn, 402)).toBe(tEn("budgetExceeded"));
  expect(rediscoveryLoadError(tEn, 409)).toBe(tEn("confirmCriteriaFirst"));
  expect(rediscoveryLoadError(tEn, 503)).toBe(tEn("unavailable"));
  expect(rediscoveryLoadError(tEn, 500)).toBe(tEn("loadFailed"));

  expect(rediscoveryAddError(tVi, 404)).toBe(tVi("notEligible"));
  expect(rediscoveryAddError(tVi, 409)).toBe(tVi("conflict"));
  expect(rediscoveryAddError(tVi, 500)).toBe(tVi("addFailed"));
});

test("toggles single and select-all candidate selections cleanly", () => {
  const one = toggleSelection(new Set(), "c-1");
  expect([...one]).toEqual(["c-1"]);
  expect([...toggleSelection(one, "c-1")]).toEqual([]);

  const all = toggleAllSelection(one, sampleCandidates);
  expect([...all].sort()).toEqual(["c-1", "c-2"]);
  expect([...toggleAllSelection(all, sampleCandidates)]).toEqual([]);
});
