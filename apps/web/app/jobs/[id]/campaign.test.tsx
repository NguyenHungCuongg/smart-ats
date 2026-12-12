import { NextIntlClientProvider } from "next-intl";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";

import type { Locale } from "../../../i18n/locale";
import { CATALOGS } from "../../../i18n/messages";
import type { CampaignDetail, CampaignSummary } from "../campaign";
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
    initialHistory?: CampaignSummary[];
  } = {},
) {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale={locale} messages={CATALOGS[locale]}>
      <Campaign
        job={props.job ?? publishedJob}
        editable={props.editable ?? true}
        initialCampaign={props.initialCampaign ?? null}
        initialHistory={props.initialHistory ?? []}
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

test("renders Rediscovery and What-if proposals at Checkpoint in vi and en with Reviewer contact redaction", () => {
  const shortfallCampaign: CampaignDetail = {
    ...checkpointCampaign,
    reflection_count: 1,
    proposals: [
      ...checkpointCampaign.proposals,
      {
        id: "prop-rd-1",
        kind: "REDISCOVERY",
        application_id: null,
        candidate_id: "cand-pool-1",
        payload: { rank: 1, similarity: 0.91, qualified: true },
        accepted: null,
        created_at: "2026-12-01T10:01:00Z",
        shortlist: null,
        rediscovery: {
          candidate_id: "cand-pool-1",
          cv_document_id: "cv-pool-1",
          full_name: "Trần Thị Pool",
          file_name: "pool.pdf",
          email: "pool.hidden@example.com",
          phone: "0933444555",
          rank: 1,
          similarity: 0.91,
          qualified: true,
          technical_score: 88,
          soft_skills_score: 82,
          experience_score: 84,
          total_score: 85.9,
          must_have_coverage: 1,
          must_have_detail: {
            matched: ["Python"],
            missing: [],
            matches: [
              { must_have: "Python", cv_skill: "Python", method: "EXACT", similarity: null },
            ],
          },
          experience_detail: null,
          rubric_grades: {
            technical: {
              grade: 5,
              reason: "Thành thạo Python và FastAPI",
              evidence: ["Xây dựng REST API bằng FastAPI"],
              grounded: true,
            },
            soft_skills: {
              grade: 4,
              reason: "Phối hợp tốt",
              evidence: [],
              grounded: true,
            },
            experience: {
              grade: 4,
              reason: "Đủ kinh nghiệm",
              evidence: [],
              grounded: true,
            },
          },
          fit_gap_report: {
            strengths: [{ text: "Kinh nghiệm FastAPI thực chiến", evidence: [], grounded: true }],
            gaps: [],
            recommendations: [],
          },
          grounding_rate: 1.0,
          anomalies: [],
        },
        what_if: null,
      },
      {
        id: "prop-wi-1",
        kind: "WHAT_IF",
        application_id: null,
        candidate_id: null,
        payload: { rank: 1, kind: "MUST_HAVE", demoted_skills: ["Kubernetes"], gain: 2 },
        accepted: null,
        created_at: "2026-12-01T10:01:00Z",
        shortlist: null,
        rediscovery: null,
        what_if: {
          rank: 1,
          kind: "MUST_HAVE",
          demoted_skills: ["Kubernetes"],
          weights_before: null,
          weights: null,
          qualified_before: 1,
          qualified_after: 3,
          gain: 2,
          newly_qualified_application_ids: ["app-2", "app-3"],
        },
      },
      {
        id: "prop-wi-2",
        kind: "WHAT_IF",
        application_id: null,
        candidate_id: null,
        payload: { rank: 2, kind: "WEIGHTS", gain: 1 },
        accepted: null,
        created_at: "2026-12-01T10:01:00Z",
        shortlist: null,
        rediscovery: null,
        what_if: {
          rank: 2,
          kind: "WEIGHTS",
          demoted_skills: [],
          weights_before: { technical: 55, soft_skills: 15, experience: 30 },
          weights: { technical: 45, soft_skills: 25, experience: 30 },
          qualified_before: 1,
          qualified_after: 2,
          gain: 1,
          newly_qualified_application_ids: ["app-4"],
        },
      },
    ],
  };

  const viHtml = render("vi", { initialCampaign: shortfallCampaign });
  expect(viHtml).toContain("Ứng viên đề xuất từ Talent Rediscovery (1)");
  expect(viHtml).toContain("Trần Thị Pool");
  expect(viHtml).toContain("pool.hidden@example.com");
  expect(viHtml).toContain("91%");
  expect(viHtml).toContain("Kinh nghiệm FastAPI thực chiến");
  expect(viHtml).toContain("Gợi ý điều chỉnh tiêu chí — What-if (2)");
  expect(viHtml).toContain("Kubernetes");
  expect(viHtml).toContain("+2 đạt chuẩn");
  expect(viHtml).toContain("Ứng viên đạt chuẩn: 1 → 3");
  expect(viHtml).toContain("45% / 25% / 30%");

  const enHtml = render("en", { initialCampaign: shortfallCampaign });
  expect(enHtml).toContain("Talent Rediscovery proposals (1)");
  expect(enHtml).toContain("What-if suggestions (2)");
  expect(enHtml).toContain("+2 qualified");
  expect(enHtml).toContain("Qualified Applications: 1 → 3");
  // Fit-Gap Report stays verbatim in en mode (NFR-USE-03).
  expect(enHtml).toContain("Kinh nghiệm FastAPI thực chiến");

  // Reviewer view omits email and phone on REDISCOVERY proposals.
  const reviewerShortfall: CampaignDetail = {
    ...shortfallCampaign,
    proposals: shortfallCampaign.proposals.map((p) => ({
      ...p,
      shortlist: p.shortlist ? { ...p.shortlist, email: undefined, phone: undefined } : null,
      rediscovery: p.rediscovery ? { ...p.rediscovery, email: undefined, phone: undefined } : null,
    })),
  };
  const reviewerHtml = render("vi", { editable: false, initialCampaign: reviewerShortfall });
  expect(reviewerHtml).toContain("Trần Thị Pool");
  expect(reviewerHtml).not.toContain("pool.hidden@example.com");
  expect(reviewerHtml).not.toContain("0933444555");
});

test("renders Checkpoint checkboxes, Approve, Revise, Reject controls and locks Revise at max rounds", () => {
  const viHtml = render("vi", { initialCampaign: checkpointCampaign });
  expect(viHtml).toContain('type="checkbox"');
  expect(viHtml).toContain("Approve (1)");
  expect(viHtml).toContain("Revise &amp; chạy lại");
  expect(viHtml).toContain("Reject");
  expect(viHtml).toContain("Lượt Revise: 0 / 3");

  const enHtml = render("en", { initialCampaign: checkpointCampaign });
  expect(enHtml).toContain("Approve (1)");
  expect(enHtml).toContain("Revise &amp; re-run");
  expect(enHtml).toContain("Reject");
  expect(enHtml).toContain("Revisions: 0 / 3");

  // At max 3 revisions, Revise textarea and submit button lock with localized notice.
  const maxed: CampaignDetail = { ...checkpointCampaign, revision_count: 3 };
  const maxedVi = render("vi", { initialCampaign: maxed });
  expect(maxedVi).toContain("Campaign đã chạm giới hạn tối đa 3 lượt Revise.");
  expect(maxedVi).toMatch(/disabled=""[^>]*>Revise &amp; chạy lại/);

  // Reviewer sees neither checkboxes nor decision buttons.
  const reviewerHtml = render("vi", { editable: false, initialCampaign: checkpointCampaign });
  expect(reviewerHtml).not.toContain('type="checkbox"');
  expect(reviewerHtml).not.toContain("Quyết định của Recruiter");
  expect(reviewerHtml).not.toContain("Revise &amp; chạy lại");

  // Archived Job hides decision controls and explains lock.
  const archivedCheckpoint = render("vi", {
    job: archivedJob,
    editable: false,
    initialCampaign: checkpointCampaign,
  });
  expect(archivedCheckpoint).toContain(
    "Job đã lưu trữ nên không thể gửi quyết định tại Checkpoint.",
  );
  expect(archivedCheckpoint).not.toContain('type="checkbox"');
});

test("renders APPROVED / REJECTED / expired banners, proposal outcomes, and Campaign history", () => {
  const approvedCampaign: CampaignDetail = {
    ...checkpointCampaign,
    status: "APPROVED",
    decided_by: "user-1",
    finished_at: "2026-12-01T10:05:00Z",
    events: [
      ...checkpointCampaign.events,
      {
        id: "ev-3",
        seq: 3,
        type: "DECISION",
        payload: { decision: "APPROVE", shortlisted_count: 1, rediscovery_added_count: 0 },
        created_at: "2026-12-01T10:05:00Z",
      },
    ],
    proposals: checkpointCampaign.proposals.map((p) => ({ ...p, accepted: true })),
  };
  const historySummary: CampaignSummary = {
    id: approvedCampaign.id,
    job_id: approvedCampaign.job_id,
    brief: approvedCampaign.brief,
    target_count: approvedCampaign.target_count,
    status: "APPROVED",
    escalation_reason: null,
    error_code: null,
    reflection_count: 0,
    revision_count: 1,
    cost_cap_usd: 2.0,
    total_cost_usd: 0.125,
    created_by: "user-1",
    decided_by: "user-1",
    created_at: "2026-12-01T10:00:00Z",
    checkpoint_at: "2026-12-01T10:01:00Z",
    finished_at: "2026-12-01T10:05:00Z",
    updated_at: "2026-12-01T10:05:00Z",
  };

  const approvedVi = render("vi", {
    initialCampaign: approvedCampaign,
    initialHistory: [historySummary],
  });
  expect(approvedVi).toContain("Campaign đã được phê duyệt.");
  expect(approvedVi).toContain("Đã áp dụng");
  expect(approvedVi).toContain("Đã phê duyệt (1 vào Shortlist, 0 từ Talent Pool)");
  expect(approvedVi).toContain("Lịch sử Campaign (1)");
  expect(approvedVi).toContain("Đang xem");

  const expiredEn = render("en", {
    initialCampaign: {
      ...checkpointCampaign,
      status: "REJECTED",
      finished_at: "2026-12-16T10:01:00Z",
      events: [
        ...checkpointCampaign.events,
        {
          id: "ev-exp",
          seq: 3,
          type: "DECISION",
          payload: { decision: "REJECT", reason: "CHECKPOINT_EXPIRED", expired_after_days: 14 },
          created_at: "2026-12-16T10:01:00Z",
        },
      ],
      proposals: checkpointCampaign.proposals.map((p) => ({ ...p, accepted: false })),
    },
  });
  expect(expiredEn).toContain("Checkpoint expired after 14 days without a Recruiter Decision.");
  expect(expiredEn).toContain("Expired after 14 days without a decision");
  expect(expiredEn).toContain("Not applied");
});
