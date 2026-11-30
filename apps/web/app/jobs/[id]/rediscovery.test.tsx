import { NextIntlClientProvider } from "next-intl";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";

import type { Locale } from "../../../i18n/locale";
import { CATALOGS } from "../../../i18n/messages";
import type { Job } from "../criteria";
import type { RediscoveryCandidate } from "../rediscovery";
import { Rediscovery } from "./rediscovery";

const confirmedJob: Job = {
  id: "job-1",
  title: "Senior Backend Engineer",
  level: "SENIOR",
  department: "Engineering",
  location: "HCM",
  work_mode: "HYBRID",
  status: "PUBLISHED",
  parse_status: "SUCCEEDED",
  parse_error: null,
  criteria: {
    skills: [{ name: "Python", must_have: true }],
    min_years_experience: 3,
    education: null,
    responsibilities: [],
    salary_range: null,
  },
  verification: null,
  weights: { technical: 55, soft_skills: 15, experience: 30 },
  criteria_confirmed_at: "2026-11-20T00:00:00Z",
  apply_deadline: null,
  published_at: "2026-11-20T00:00:00Z",
  public_apply_enabled: false,
  public_slug: null,
};

const candidates: RediscoveryCandidate[] = [
  {
    candidate_id: "cand-1",
    full_name: "Nguyễn Văn An",
    email: "an.nguyen@example.com",
    cv_document_id: "cv-1",
    file_name: "nguyen-van-an.pdf",
    last_activity_at: "2026-11-18T10:00:00Z",
    similarity: 0.8765,
  },
];

function render(
  locale: Locale,
  props: { job?: Job; editable?: boolean; initialCandidates?: RediscoveryCandidate[] | null } = {},
) {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale={locale} messages={CATALOGS[locale]}>
      <Rediscovery
        job={props.job ?? confirmedJob}
        editable={props.editable ?? true}
        initialCandidates={
          props.initialCandidates === undefined ? candidates : props.initialCandidates
        }
      />
    </NextIntlClientProvider>,
  );
}

test("renders Talent Rediscovery candidates with similarity, email, CV file, and add action in vi and en", () => {
  const viHtml = render("vi");
  expect(viHtml).toContain("Talent Rediscovery");
  expect(viHtml).toContain("Nguyễn Văn An");
  expect(viHtml).toContain("an.nguyen@example.com");
  expect(viHtml).toContain("nguyen-van-an.pdf");
  expect(viHtml).toContain("87,7%");
  expect(viHtml).toContain("Đưa vào Job (Screening)");

  const enHtml = render("en");
  expect(enHtml).toContain("Talent Rediscovery");
  expect(enHtml).toContain("87.7%");
  expect(enHtml).toContain("Add to Job (Screening)");
});

test("prompts to confirm criteria when Job criteria are not confirmed yet", () => {
  const html = render("en", {
    job: { ...confirmedJob, criteria_confirmed_at: null },
    initialCandidates: null,
  });
  expect(html).toContain("Confirm the Job&#x27;s criteria before searching the Talent Pool.");
  expect(html).not.toContain("Add to Job (Screening)");
});

test("disables selection, search, and Add to Job controls when Job is archived (read-only)", () => {
  const html = render("en", {
    job: { ...confirmedJob, status: "ARCHIVED" },
    editable: false,
  });
  expect(html).toContain("Archived Jobs are read-only");
  expect(html).toContain('type="checkbox" disabled=""');
  expect(html).toContain('disabled="" class="button-outline">Refresh');
  expect(html).toContain('disabled="" class="button-outline">Add to Job (Screening)');
});

test("renders empty state when no matching Talent Pool candidates are found", () => {
  const html = render("vi", { initialCandidates: [] });
  expect(html).toContain("Không tìm thấy ứng viên phù hợp nào trong Talent Pool");
});
