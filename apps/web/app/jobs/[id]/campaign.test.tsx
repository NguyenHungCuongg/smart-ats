import { NextIntlClientProvider } from "next-intl";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";

import type { Locale } from "../../../i18n/locale";
import { CATALOGS } from "../../../i18n/messages";
import type { CampaignDetail } from "../campaign";
import type { Job } from "../criteria";
import { Campaign } from "./campaign";

const publishedJob: Job = {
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

const archivedJob: Job = { ...publishedJob, status: "ARCHIVED" };

const checkpointCampaign: CampaignDetail = {
  id: "camp-1",
  job_id: "job-1",
  brief: "Find top 2 Python & PostgreSQL backend engineers.",
  target_count: 2,
  status: "AWAITING_DECISION",
  escalation_reason: null,
  error_code: null,
  reflection_count: 0,
  revision_count: 0,
  cost_cap_usd: 2.0,
  total_cost_usd: 0.125,
  created_by: "user-1",
  decided_by: null,
  created_at: "2026-12-01T10:00:00Z",
  checkpoint_at: "2026-12-01T10:01:00Z",
  finished_at: null,
  updated_at: "2026-12-01T10:01:00Z",
  events: [
    {
      id: "ev-1",
      seq: 1,
      type: "PLAN",
      payload: {
        rationale: "Score active candidates and draft top 2.",
        steps: [{ tool: "run_scoring", reason: "Score pending" }],
      },
      created_at: "2026-12-01T10:00:05Z",
    },
    {
      id: "ev-2",
      seq: 2,
      type: "CHECKPOINT",
      payload: { proposal_count: 1, qualified_count: 1, target_count: 2 },
      created_at: "2026-12-01T10:01:00Z",
    },
  ],
  proposals: [
    {
      id: "prop-1",
      kind: "SHORTLIST",
      application_id: "app-1",
      candidate_id: null,
      payload: { rank: 1, qualified: true },
      accepted: null,
      created_at: "2026-12-01T10:01:00Z",
      shortlist: {
        application_id: "app-1",
        candidate_id: "cand-1",
        full_name: "Nguyễn Văn An",
        email: "an.nguyen@example.com",
        phone: "0901234567",
        stage: "APPLIED",
        rank: 1,
        qualified: true,
        scoring_run_id: "run-1",
        technical_score: 92,
        soft_skills_score: 80,
        experience_score: 88,
        total_score: 89,
        must_have_coverage: 1,
        must_have_detail: {
          matched: ["Python"],
          missing: [],
          matches: [{ must_have: "Python", cv_skill: "Python", method: "EXACT", similarity: null }],
        },
        experience_detail: {
          entries: [
            {
              company: "Acme",
              title: "Backend Dev",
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
            reason: "Kinh nghiệm Python vững",
            evidence: ["Xây dựng API bằng Python"],
            grounded: true,
          },
          soft_skills: {
            grade: 4,
            reason: "Làm việc nhóm tốt",
            evidence: ["Làm việc nhóm 5 người"],
            grounded: true,
          },
          experience: {
            grade: 5,
            reason: "Đủ 4 năm kinh nghiệm",
            evidence: ["Backend Dev tại Acme"],
            grounded: true,
          },
        },
        fit_gap_report: {
          strengths: [
            { text: "Python rất vững", evidence: ["Xây dựng API bằng Python"], grounded: true },
          ],
          gaps: [{ text: "Thiếu Kubernetes", evidence: [], grounded: false }],
          recommendations: [
            { text: "Hỏi sâu về triển khai hệ thống", evidence: [], grounded: true },
          ],
        },
        grounding_rate: 0.9,
        anomalies: ["Khoảng trống việc làm 8 tháng"],
        interview_questions: {
          status: "SUCCEEDED",
          model: "gpt-6-sol",
          prompt_version: "v1",
          created_at: "2026-12-01T10:00:55Z",
          error_code: null,
          questions: [
            {
              target_type: "GAP",
              target_text: "Thiếu Kubernetes",
              question: "Hãy kể về một lần bạn triển khai dịch vụ lên production?",
              purpose: "Kiểm tra kinh nghiệm vận hành.",
              follow_up: "Bạn xử lý sự cố như thế nào?",
              good_answer_signals: "Nêu rõ quy trình CI/CD và giám sát.",
            },
          ],
        },
      },
    },
  ],
};

function render(
  locale: Locale,
  props: {
    job?: Job;
    editable?: boolean;
    initialCampaign?: CampaignDetail | null;
  } = {},
) {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale={locale} messages={CATALOGS[locale]}>
      <Campaign
        job={props.job ?? publishedJob}
        editable={props.editable ?? true}
        initialCampaign={props.initialCampaign ?? null}
      />
    </NextIntlClientProvider>,
  );
}

test("renders create Campaign form for editable Recruiter in vi and en", () => {
  const viHtml = render("vi");
  expect(viHtml).toContain("Smart Recruitment Agent");
  expect(viHtml).toContain("Campaign Brief");
  expect(viHtml).toContain("Chạy Campaign");
  expect(viHtml).toContain("Trần chi phí (USD)");

  const enHtml = render("en");
  expect(enHtml).toContain("Start Campaign");
  expect(enHtml).toContain("Target shortlist count");
  expect(enHtml).toContain("Cost cap (USD)");
});

test("renders Checkpoint Shortlist proposal, Fit-Gap Report, anomalies, STAR questions, log, and Cancel", () => {
  const viHtml = render("vi", { initialCampaign: checkpointCampaign });
  expect(viHtml).toContain("Checkpoint — Chờ quyết định của Recruiter");
  expect(viHtml).toContain("Hủy Campaign");
  expect(viHtml).toContain("Nguyễn Văn An");
  expect(viHtml).toContain("an.nguyen@example.com");
  expect(viHtml).toContain("Khoảng trống việc làm 8 tháng");
  expect(viHtml).toContain("Python rất vững");
  expect(viHtml).toContain("Hãy kể về một lần bạn triển khai dịch vụ lên production?");
  expect(viHtml).toContain("Nhật ký lập luận");
  expect(viHtml).toContain("Score active candidates and draft top 2.");

  const enHtml = render("en", { initialCampaign: checkpointCampaign });
  expect(enHtml).toContain("Checkpoint — Awaiting Recruiter Decision");
  expect(enHtml).toContain("Cancel");
  // Fit-Gap Report and STAR questions are kept verbatim, never translated (NFR-USE-03).
  expect(enHtml).toContain("Python rất vững");
  expect(enHtml).toContain("Hãy kể về một lần bạn triển khai dịch vụ lên production?");
});

test("renders Escalation alert at Checkpoint when escalation_reason is present", () => {
  const escalated: CampaignDetail = {
    ...checkpointCampaign,
    escalation_reason: "No active Applications are available for this Job.",
    proposals: [],
  };
  const viHtml = render("vi", { initialCampaign: escalated });
  expect(viHtml).toContain("Escalation — Chưa đạt số lượng mục tiêu");
  expect(viHtml).toContain("No active Applications are available for this Job.");
});

test("hides create and cancel controls for Reviewer and locks archived Jobs", () => {
  const reviewerCampaign: CampaignDetail = {
    ...checkpointCampaign,
    proposals: checkpointCampaign.proposals.map((p) => ({
      ...p,
      shortlist: p.shortlist
        ? {
            ...p.shortlist,
            email: undefined,
            phone: undefined,
          }
        : null,
    })),
  };
  const reviewerHtml = render("vi", { editable: false, initialCampaign: reviewerCampaign });
  expect(reviewerHtml).toContain("Nguyễn Văn An");
  expect(reviewerHtml).not.toContain("an.nguyen@example.com");
  expect(reviewerHtml).not.toContain("0901234567");
  expect(reviewerHtml).not.toContain("Hủy Campaign");
  expect(reviewerHtml).not.toContain("Chạy Campaign");

  const archivedHtml = render("vi", { job: archivedJob, editable: false, initialCampaign: null });
  expect(archivedHtml).toContain("Job đã lưu trữ nên không thể tạo Campaign mới.");
  expect(archivedHtml).not.toContain("Chạy Campaign");
});
