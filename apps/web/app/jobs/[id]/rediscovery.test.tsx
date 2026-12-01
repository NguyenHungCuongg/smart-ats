import { NextIntlClientProvider } from "next-intl";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";

import type { Locale } from "../../../i18n/locale";
import { CATALOGS } from "../../../i18n/messages";
import type { Job } from "../criteria";
import type { RediscoveryCandidate, RediscoveryScore } from "../rediscovery";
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

const scoredDetail: RediscoveryScore = {
  status: "SCORED",
  cv_document_id: "cv-1",
  model: "gpt-4o",
  embedding_model: "text-embedding-3-small",
  prompt_version: "v2",
  rubric_version: "v1",
  technical_score: 88,
  soft_skills_score: 75,
  experience_score: 90,
  total_score: 86.65,
  must_have_coverage: 1,
  must_have_detail: {
    matched: ["Python"],
    missing: [],
    matches: [{ must_have: "Python", cv_skill: "python", method: "EXACT", similarity: null }],
  },
  experience_detail: {
    entries: [
      {
        company: "Acme Corp",
        title: "Backend Engineer",
        start: "01/2022",
        end: "nay",
        months: 48,
      },
    ],
    total_months: 48,
    unreadable: [],
  },
  rubric_grades: {
    technical: {
      grade: 5,
      reason: "Kinh nghiệm Python mạnh",
      evidence: ["Xây dựng API bằng Python"],
      grounded: true,
    },
    soft_skills: {
      grade: 4,
      reason: "Phối hợp nhóm tốt",
      evidence: ["Làm việc nhóm 5 người"],
      grounded: true,
    },
    experience: {
      grade: 5,
      reason: "4 năm đúng lĩnh vực",
      evidence: ["Backend Engineer tại Acme Corp"],
      grounded: true,
    },
  },
  fit_gap_report: {
    strengths: [
      { text: "Python rất vững", evidence: ["Xây dựng API bằng Python"], grounded: true },
    ],
    gaps: [{ text: "Chưa nêu kinh nghiệm Kubernetes", evidence: [], grounded: false }],
    recommendations: [
      { text: "Trao đổi thêm về triển khai hệ thống", evidence: [], grounded: true },
    ],
  },
  grounding_rate: 0.85,
  error_code: null,
  created_at: "2026-11-21T00:00:00Z",
  updated_at: "2026-11-21T00:00:00Z",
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
    anomalies: [],
    score: null,
    stale_score: false,
  },
];

function render(
  locale: Locale,
  props: {
    job?: Job;
    editable?: boolean;
    initialCandidates?: RediscoveryCandidate[] | null;
    initialScoringRunning?: boolean;
  } = {},
) {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale={locale} messages={CATALOGS[locale]}>
      <Rediscovery
        job={props.job ?? confirmedJob}
        editable={props.editable ?? true}
        initialCandidates={
          props.initialCandidates === undefined ? candidates : props.initialCandidates
        }
        initialScoringRunning={props.initialScoringRunning}
      />
    </NextIntlClientProvider>,
  );
}

test("renders Talent Rediscovery candidates with Top K control, similarity, email, CV file, and add action in vi and en", () => {
  const viHtml = render("vi");
  expect(viHtml).toContain("Talent Rediscovery");
  expect(viHtml).toContain("Nguyễn Văn An");
  expect(viHtml).toContain("an.nguyen@example.com");
  expect(viHtml).toContain("nguyen-van-an.pdf");
  expect(viHtml).toContain("87,7%");
  expect(viHtml).toContain("Top K chấm điểm");
  expect(viHtml).toContain("Chấm điểm Top 20");
  expect(viHtml).toContain("Đưa vào Job (Screening)");

  const enHtml = render("en");
  expect(enHtml).toContain("Talent Rediscovery");
  expect(enHtml).toContain("87.7%");
  expect(enHtml).toContain("Top K to score");
  expect(enHtml).toContain("Score Top 20");
  expect(enHtml).toContain("Add to Job (Screening)");
});

test("renders full 3-axis scores, Must-have Coverage, Experience Timeline, Fit-Gap Report, and stale CV badge on SCORED candidates", () => {
  const scoredCandidate: RediscoveryCandidate = {
    ...candidates[0],
    cv_document_id: "cv-2",
    score: scoredDetail,
    stale_score: true,
  };
  const viHtml = render("vi", { initialCandidates: [scoredCandidate] });
  expect(viHtml).toContain('<details open=""');
  expect(viHtml).toContain("Chi tiết điểm &amp; Fit-Gap Report");
  expect(viHtml).toContain("#1");
  expect(viHtml).toContain("CV đã thay đổi");
  expect(viHtml).toContain("86,65");
  expect(viHtml).toContain("Technical Fit");
  expect(viHtml).toContain("Soft-Skill Claims");
  expect(viHtml).toContain("Experience Fit");
  expect(viHtml).toContain("Python: python trong CV (khớp chính xác)");
  expect(viHtml).toContain("Acme Corp");
  expect(viHtml).toContain("Python rất vững");
  expect(viHtml).toContain("Xây dựng API bằng Python");
  expect(viHtml).toContain("Chưa nêu kinh nghiệm Kubernetes");

  const enHtml = render("en", { initialCandidates: [scoredCandidate] });
  expect(enHtml).toContain("Score details &amp; Fit-Gap Report");
  expect(enHtml).toContain("CV changed");
  expect(enHtml).toContain("86.65");
  expect(enHtml).toContain("Python: python in the CV (exact)");
});

test("renders PENDING status and disables Top K scoring while scoring is running", () => {
  const pendingCandidate: RediscoveryCandidate = {
    ...candidates[0],
    score: { ...scoredDetail, status: "PENDING", total_score: null },
  };
  const html = render("en", {
    initialCandidates: [pendingCandidate],
    initialScoringRunning: true,
  });
  expect(html).toContain("Scoring Top K Rediscovery candidates…");
  expect(html).toContain("Running 3-axis scoring…");
  expect(html).toContain('disabled="" class="button-outline">Score Top 20');
});

test("renders retry button for LLM_UNAVAILABLE and STUCK failures, but hides it for deterministic SCORING_FAILED", () => {
  const list: RediscoveryCandidate[] = [
    {
      ...candidates[0],
      candidate_id: "cand-transient",
      full_name: "Ứng Viên Lỗi Tạm",
      score: { ...scoredDetail, status: "FAILED", error_code: "LLM_UNAVAILABLE" },
    },
    {
      ...candidates[0],
      candidate_id: "cand-stuck",
      full_name: "Ứng Viên Bị Treo",
      score: { ...scoredDetail, status: "FAILED", error_code: "STUCK" },
    },
    {
      ...candidates[0],
      candidate_id: "cand-det",
      full_name: "Ứng Viên Lỗi Tất Định",
      score: { ...scoredDetail, status: "FAILED", error_code: "SCORING_FAILED" },
    },
  ];
  const html = render("vi", { initialCandidates: list });
  expect(html).toContain('aria-label="Chấm lại Ứng Viên Lỗi Tạm"');
  expect(html).toContain('aria-label="Chấm lại Ứng Viên Bị Treo"');
  expect(html).not.toContain('aria-label="Chấm lại Ứng Viên Lỗi Tất Định"');
});

test("prompts to confirm criteria when Job criteria are not confirmed yet", () => {
  const html = render("en", {
    job: { ...confirmedJob, criteria_confirmed_at: null },
    initialCandidates: null,
  });
  expect(html).toContain("Confirm the Job&#x27;s criteria before searching the Talent Pool.");
  expect(html).not.toContain("Add to Job (Screening)");
});

test("disables selection, search, Top K scoring, and Add to Job controls when Job is archived (read-only)", () => {
  const html = render("en", {
    job: { ...confirmedJob, status: "ARCHIVED" },
    editable: false,
  });
  expect(html).toContain("Archived Jobs are read-only");
  expect(html).toContain('type="checkbox" disabled=""');
  expect(html).toContain('disabled="" class="button-outline">Refresh');
  expect(html).toContain('disabled="" class="button-outline">Score Top 20');
  expect(html).toContain('disabled="" class="button-outline">Add to Job (Screening)');
});

test("renders empty state when no matching Talent Pool candidates are found", () => {
  const html = render("vi", { initialCandidates: [] });
  expect(html).toContain("Không tìm thấy ứng viên phù hợp nào trong Talent Pool");
});
