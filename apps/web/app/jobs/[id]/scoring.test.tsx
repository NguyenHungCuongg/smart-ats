import { NextIntlClientProvider } from "next-intl";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";

import type { Locale } from "../../../i18n/locale";
import { CATALOGS } from "../../../i18n/messages";
import type { Job } from "../criteria";
import type { ScoreResult, ScoringRun } from "../scoring";
import { Result, Scoring } from "./scoring";

const claim = { text: "Python vững", evidence: [], grounded: true };
const axis = { reason: "theo rubric", evidence: [], grounded: true, grade: 4 };

// Scored by v0: must_have_detail holds names only, and there is no experience_detail.
const v0: ScoreResult = {
  application_id: "app-1",
  full_name: "Nguyễn Văn An",
  stage: "APPLIED",
  version: 0,
  status: "SCORED",
  cv_document_id: "cv-1",
  current_cv_document_id: "cv-1",
  technical_score: 80,
  soft_skills_score: 50,
  experience_score: 75,
  total_score: 74,
  must_have_coverage: 0.5,
  must_have_detail: { matched: ["Python"], missing: ["Kubernetes"] },
  experience_detail: null,
  rubric_grades: { technical: axis, soft_skills: axis, experience: axis },
  fit_gap_report: { strengths: [claim], gaps: [claim], recommendations: [claim] },
  anomalies: [],
  error_code: null,
  interview_questions: null,
};

const v1: ScoreResult = {
  ...v0,
  must_have_detail: {
    matched: ["Python", "REST API"],
    missing: ["Kubernetes"],
    matches: [
      { must_have: "Python", cv_skill: "python", method: "EXACT", similarity: null },
      {
        must_have: "REST API",
        cv_skill: "RESTful services",
        method: "SEMANTIC",
        similarity: 0.9512,
      },
    ],
  },
  experience_detail: {
    entries: [
      {
        company: "Công ty ABC",
        title: "Backend Developer",
        start: "03/2021",
        end: "nay",
        months: 69,
      },
      { company: "Acme", title: "Intern", start: "2020", end: "2020", months: 12 },
    ],
    total_months: 81,
    unreadable: [{ company: "Beta", title: "Tester", start: null, end: "05/2019", months: null }],
  },
};

const render = (locale: Locale, result: ScoreResult) =>
  renderToStaticMarkup(
    <NextIntlClientProvider locale={locale} messages={CATALOGS[locale]}>
      <Result result={result} />
    </NextIntlClientProvider>,
  );

test("a v1 Score Result shows the CV skill and method of each match, and the timeline", () => {
  const html = render("en", v1);

  // Skill names, companies and titles as the CV and JD write them, never translated.
  expect(html).toContain("Python: python in the CV (exact)");
  expect(html).toContain("REST API: RESTful services in the CV (by meaning, similarity 0.95)");
  expect(html).toContain("Missing: Kubernetes");
  expect(html).toContain("Experience timeline: 6.8 years in total");
  expect(html).toContain("Backend Developer · Công ty ABC (03/2021 – nay): 69 months");
  expect(html).toContain("Intern · Acme (2020 – 2020): 12 months");
  expect(html).toContain("Couldn&#x27;t count: Tester · Beta (— – 05/2019)");
});

test("in Vietnamese, with numbers in the Vietnamese format", () => {
  const html = render("vi", v1);

  expect(html).toContain("REST API: RESTful services trong CV (theo nghĩa, độ tương đồng 0,95)");
  expect(html).toContain("Python: python trong CV (khớp chính xác)");
  expect(html).toContain("Timeline kinh nghiệm: tổng 6,8 năm");
  expect(html).toContain("Backend Developer · Công ty ABC (03/2021 – nay): 69 tháng");
  expect(html).toContain("Không tính được: Tester · Beta (— – 05/2019)");
});

test("a v0 Score Result still shows its matched and missing names, without a timeline", () => {
  const html = render("en", v0);

  expect(html).toContain("Matched: Python");
  expect(html).toContain("Missing: Kubernetes");
  expect(html).not.toContain("Experience timeline");
  expect(html).not.toContain("in the CV");
});

test("shows Retry scoring button only on editable FAILED results with LLM_UNAVAILABLE", () => {
  const failedRetryable: ScoreResult = {
    ...v1,
    status: "FAILED",
    technical_score: null,
    soft_skills_score: null,
    experience_score: null,
    total_score: null,
    must_have_coverage: null,
    must_have_detail: null,
    experience_detail: null,
    rubric_grades: null,
    fit_gap_report: null,
    error_code: "LLM_UNAVAILABLE",
  };
  const withRetry = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result result={failedRetryable} onRetry={() => {}} />
    </NextIntlClientProvider>,
  );
  expect(withRetry).toContain("The AI service was temporarily unavailable.");
  expect(withRetry).toContain("Retry scoring");

  const readOnly = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result result={failedRetryable} />
    </NextIntlClientProvider>,
  );
  expect(readOnly).toContain("The AI service was temporarily unavailable.");
  expect(readOnly).not.toContain("Retry scoring");

  const nonRetryable = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result result={{ ...failedRetryable, error_code: "SCORING_FAILED" }} onRetry={() => {}} />
    </NextIntlClientProvider>,
  );
  expect(nonRetryable).toContain("The AI call failed.");
  expect(nonRetryable).not.toContain("Retry scoring");

  const scoredHtml = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result result={v1} onRetry={() => {}} />
    </NextIntlClientProvider>,
  );
  expect(scoredHtml).not.toContain("Retry scoring");
});

const SAMPLE_JOB: Job = {
  id: "job-1",
  title: "Backend Engineer",
  level: "MID",
  department: "Engineering",
  location: "HCMC",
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
  criteria_confirmed_at: "2026-11-01T08:00:00Z",
  apply_deadline: null,
  public_apply_enabled: false,
  public_slug: null,
};

const SAMPLE_RUN: ScoringRun = {
  id: "run-1",
  status: "PARTIAL",
  running: false,
  weights: { technical: 55, soft_skills: 15, experience: 30 },
  model: "gpt-4.1-mini",
  created_at: "2026-11-28T09:00:00Z",
  completed_at: "2026-11-28T09:02:00Z",
  results: [
    {
      ...v1,
      application_id: "app-top",
      full_name: "Trần Minh Quân",
      stage: "SCREENING",
      version: 2,
      total_score: 88,
      anomalies: [],
    },
    {
      ...v1,
      application_id: "app-anomaly",
      full_name: "Lê Thị Mai",
      stage: "APPLIED",
      version: 0,
      total_score: 74,
      anomalies: ["Khoảng trống việc làm 14 tháng (01/2022 – 03/2023)"],
    },
    {
      ...v1,
      application_id: "app-pending",
      full_name: "Phạm Văn Bình",
      stage: "APPLIED",
      version: 0,
      status: "PENDING",
      technical_score: null,
      soft_skills_score: null,
      experience_score: null,
      total_score: null,
      must_have_coverage: null,
      must_have_detail: null,
      experience_detail: null,
      rubric_grades: null,
      fit_gap_report: null,
      anomalies: [],
    },
  ],
};

const renderScoring = (
  locale: Locale,
  { editable, job = SAMPLE_JOB }: { editable: boolean; job?: Job },
) =>
  renderToStaticMarkup(
    <NextIntlClientProvider locale={locale} messages={CATALOGS[locale]}>
      <Scoring job={job} editable={editable} applications={3} initialRun={SAMPLE_RUN} />
    </NextIntlClientProvider>,
  );

test("Result shows rank, Stage badge, verbatim anomalies, and checkbox only when selectable", () => {
  const withAnomalies = renderToStaticMarkup(
    <NextIntlClientProvider locale="vi" messages={CATALOGS.vi}>
      <Result
        result={SAMPLE_RUN.results[1]}
        rank={2}
        selectable={true}
        selected={true}
        onToggleSelect={() => {}}
      />
    </NextIntlClientProvider>,
  );
  expect(withAnomalies).toContain("#2");
  expect(withAnomalies).toContain("Applied");
  expect(withAnomalies).toContain("1 bất thường");
  expect(withAnomalies).toContain("Cờ bất thường trong CV");
  expect(withAnomalies).toContain("Khoảng trống việc làm 14 tháng (01/2022 – 03/2023)");
  expect(withAnomalies).toContain('type="checkbox"');
  expect(withAnomalies).toContain('aria-label="Chọn Lê Thị Mai"');

  const withoutAnomaliesEn = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result result={SAMPLE_RUN.results[0]} rank={1} selectable={false} />
    </NextIntlClientProvider>,
  );
  expect(withoutAnomaliesEn).toContain("#1");
  expect(withoutAnomaliesEn).toContain("Screening");
  expect(withoutAnomaliesEn).not.toContain("CV anomalies");
  expect(withoutAnomaliesEn).not.toContain('type="checkbox"');
});

test("Scoring shows ranking, filters, Top N controls, checkboxes, and Confirm Shortlist for Recruiter", () => {
  const viHtml = renderScoring("vi", { editable: true });
  expect(viHtml).toContain("Lọc bảng xếp hạng");
  expect(viHtml).toContain("Total từ");
  expect(viHtml).toContain("Technical Fit từ");
  expect(viHtml).toContain("Soft-Skill Claims từ");
  expect(viHtml).toContain("Experience Fit từ");
  expect(viHtml).toContain("Must-have Coverage từ (%)");
  expect(viHtml).toContain("Cờ bất thường");
  expect(viHtml).toContain("Gợi ý Top N");
  expect(viHtml).toContain("Chọn Top 5");
  expect(viHtml).toContain("Chốt Shortlist");
  expect(viHtml).toContain("#1");
  expect(viHtml).toContain("#2");
  expect(viHtml).toContain('aria-label="Chọn Trần Minh Quân"');
  expect(viHtml).toContain('aria-label="Chọn Lê Thị Mai"');
  // PENDING result has no checkbox
  expect(viHtml).not.toContain('aria-label="Chọn Phạm Văn Bình"');

  const enHtml = renderScoring("en", { editable: true });
  expect(enHtml).toContain("Filter ranking");
  expect(enHtml).toContain("Min Total");
  expect(enHtml).toContain("Min Must-have Coverage (%)");
  expect(enHtml).toContain("Suggest Top N");
  expect(enHtml).toContain("Select Top 5");
  expect(enHtml).toContain("Confirm Shortlist");
});

test("Scoring shows ranking and filters but hides selection, Top N, and Shortlist for Reviewer or ARCHIVED Job", () => {
  for (const job of [SAMPLE_JOB, { ...SAMPLE_JOB, status: "ARCHIVED" as const }]) {
    const html = renderScoring("en", { editable: false, job });
    expect(html).toContain("Filter ranking");
    expect(html).toContain("#1");
    expect(html).toContain("Screening");
    expect(html).toContain("1 anomaly");
    expect(html).toContain("Khoảng trống việc làm 14 tháng (01/2022 – 03/2023)");
    expect(html).not.toContain('type="checkbox"');
    expect(html).not.toContain("Suggest Top N");
    expect(html).not.toContain("Select Top 5");
    expect(html).not.toContain("Confirm Shortlist");
    expect(html).not.toContain("Generate interview questions");
  }
});

const SAMPLE_QUESTIONS: NonNullable<ScoreResult["interview_questions"]> = {
  status: "SUCCEEDED",
  model: "gpt-4.1-mini",
  prompt_version: "v1",
  created_at: "2026-11-29T09:00:00Z",
  error_code: null,
  questions: [
    {
      target_type: "GAP",
      target_text: "Thiếu Kubernetes",
      question: "Hãy kể về một lần bạn triển khai dịch vụ lên hạ tầng mới theo STAR?",
      purpose: "Đánh giá khả năng học và làm chủ Kubernetes.",
      follow_up: "Bạn đã khắc phục lỗi cấu hình đầu tiên ra sao?",
      good_answer_signals: "Nêu rõ bối cảnh, các bước thử nghiệm và kết quả đo được.",
    },
    {
      target_type: "SOFT_SKILL_CLAIM",
      target_text: "Dẫn dắt nhóm 3 người",
      question: "Mô tả một lần nhóm bạn gặp bất đồng kỹ thuật và cách bạn xử lý?",
      purpose: "Kiểm chứng kỹ năng dẫn dắt nhóm tự khai trong CV.",
      follow_up: "Khi không đạt đồng thuận, bạn chốt phương án thế nào?",
      good_answer_signals: "Thể hiện lắng nghe, lập luận dựa trên dữ liệu và trách nhiệm.",
    },
  ],
};

test("Result renders 4-part STAR interview questions, PENDING, retryable FAILED, and hides actions for read-only", () => {
  const withQuestions: ScoreResult = { ...v1, interview_questions: SAMPLE_QUESTIONS };

  const viEditable = renderToStaticMarkup(
    <NextIntlClientProvider locale="vi" messages={CATALOGS.vi}>
      <Result result={withQuestions} onGenerateQuestions={() => {}} onRetryQuestions={() => {}} />
    </NextIntlClientProvider>,
  );
  expect(viEditable).toContain("Câu hỏi phỏng vấn");
  expect(viEditable).toContain("Gap");
  expect(viEditable).toContain("Thiếu Kubernetes");
  expect(viEditable).toContain("Soft-Skill Claim");
  expect(viEditable).toContain("Dẫn dắt nhóm 3 người");
  expect(viEditable).toContain("Câu hỏi STAR");
  expect(viEditable).toContain("Mục đích đánh giá");
  expect(viEditable).toContain("Góc hỏi bổ trợ");
  expect(viEditable).toContain("Tín hiệu câu trả lời tốt");
  expect(viEditable).toContain(
    "Hãy kể về một lần bạn triển khai dịch vụ lên hạ tầng mới theo STAR?",
  );
  expect(viEditable).toContain("Sinh lại câu hỏi");

  // Reviewer / ARCHIVED Job sees all 4 parts but no generate/retry buttons.
  const enReadOnly = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result result={withQuestions} />
    </NextIntlClientProvider>,
  );
  expect(enReadOnly).toContain("Interview questions");
  expect(enReadOnly).toContain("STAR question");
  expect(enReadOnly).toContain("Evaluation purpose");
  expect(enReadOnly).toContain("Follow-up angle");
  expect(enReadOnly).toContain("Good answer signals");
  expect(enReadOnly).toContain("Thiếu Kubernetes");
  expect(enReadOnly).not.toContain("Regenerate questions");
  expect(enReadOnly).not.toContain("Generate questions");

  // PENDING state shows live status and hides generate button.
  const pendingHtml = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result
        result={{
          ...v1,
          interview_questions: {
            status: "PENDING",
            model: "gpt-4.1-mini",
            prompt_version: "v1",
            created_at: "2026-11-29T09:00:00Z",
            error_code: null,
            questions: null,
          },
        }}
        onGenerateQuestions={() => {}}
      />
    </NextIntlClientProvider>,
  );
  expect(pendingHtml).toContain("Generating interview questions…");
  expect(pendingHtml).not.toContain("Generate questions");

  // FAILED with STUCK or LLM_UNAVAILABLE shows retry button only when editable.
  for (const code of ["LLM_UNAVAILABLE", "STUCK"] as const) {
    const failedResult: ScoreResult = {
      ...v1,
      interview_questions: {
        status: "FAILED",
        model: "gpt-4.1-mini",
        prompt_version: "v1",
        created_at: "2026-11-29T09:00:00Z",
        error_code: code,
        questions: null,
      },
    };
    const editableRetry = renderToStaticMarkup(
      <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
        <Result result={failedResult} onGenerateQuestions={() => {}} onRetryQuestions={() => {}} />
      </NextIntlClientProvider>,
    );
    expect(editableRetry).toContain("Retry questions");

    const readOnlyFailed = renderToStaticMarkup(
      <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
        <Result result={failedResult} />
      </NextIntlClientProvider>,
    );
    expect(readOnlyFailed).not.toContain("Retry questions");
  }

  // FAILED with QUESTION_GEN_FAILED hides Retry questions but keeps Generate questions when editable.
  const detFailed = renderToStaticMarkup(
    <NextIntlClientProvider locale="en" messages={CATALOGS.en}>
      <Result
        result={{
          ...v1,
          interview_questions: {
            status: "FAILED",
            model: "gpt-4.1-mini",
            prompt_version: "v1",
            created_at: "2026-11-29T09:00:00Z",
            error_code: "QUESTION_GEN_FAILED",
            questions: null,
          },
        }}
        onGenerateQuestions={() => {}}
        onRetryQuestions={() => {}}
      />
    </NextIntlClientProvider>,
  );
  expect(detFailed).not.toContain("Retry questions");
  expect(detFailed).toContain("Generate questions");
});
