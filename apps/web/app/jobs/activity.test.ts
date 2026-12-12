import { createTranslator } from "next-intl";
import { expect, test } from "vitest";

import type { Locale } from "../../i18n/locale";
import { CATALOGS } from "../../i18n/messages";
import { type ActivityEntry, actorBadge, formatActivity, formatActor } from "./activity";

function translators(locale: Locale) {
  const messages = CATALOGS[locale];
  return {
    t: createTranslator({ locale, messages, namespace: "activity" }),
    statusName: createTranslator({ locale, messages, namespace: "lifecycle.status" }),
    jobField: createTranslator({ locale, messages, namespace: "job" }),
    stageName: createTranslator({ locale, messages, namespace: "pipeline.stage" }),
    sourceName: createTranslator({ locale, messages, namespace: "pipeline.source" }),
    locale,
  };
}

function render(entry: ActivityEntry, locale: Locale): string {
  return formatActivity(entry, translators(locale));
}

const USER_ACTOR = { id: "00000000-0000-0000-0000-000000000001", full_name: "Nguyễn Văn An" };

function makeEntry(
  action: ActivityEntry["action"],
  overrides: Partial<ActivityEntry> = {},
): ActivityEntry {
  return {
    id: "00000000-0000-0000-0000-000000000099",
    action,
    actor_type: "USER",
    actor: USER_ACTOR,
    before: null,
    after: null,
    created_at: "2026-11-16T06:00:00Z",
    ...overrides,
  };
}

test("formats all four actor types and their badges in vi and en", () => {
  const vi = translators("vi").t;
  const en = translators("en").t;

  expect(formatActor({ actor_type: "USER", actor: USER_ACTOR }, vi)).toBe("Nguyễn Văn An");
  expect(formatActor({ actor_type: "USER", actor: USER_ACTOR }, en)).toBe("Nguyễn Văn An");
  expect(actorBadge("USER", vi)).toBeNull();
  expect(actorBadge("USER", en)).toBeNull();

  expect(formatActor({ actor_type: "SYSTEM", actor: null }, vi)).toBe("Hệ thống");
  expect(formatActor({ actor_type: "SYSTEM", actor: null }, en)).toBe("System");
  expect(actorBadge("SYSTEM", vi)).toBe("Hệ thống");
  expect(actorBadge("SYSTEM", en)).toBe("System");

  expect(formatActor({ actor_type: "PUBLIC", actor: null }, vi)).toBe("Ứng viên (Public Apply)");
  expect(formatActor({ actor_type: "PUBLIC", actor: null }, en)).toBe("Candidate (Public Apply)");
  expect(actorBadge("PUBLIC", vi)).toBe("Public Apply");
  expect(actorBadge("PUBLIC", en)).toBe("Public Apply");

  expect(formatActor({ actor_type: "AGENT", actor: USER_ACTOR }, vi)).toBe("Agent (Nguyễn Văn An)");
  expect(formatActor({ actor_type: "AGENT", actor: USER_ACTOR }, en)).toBe("Agent (Nguyễn Văn An)");
  expect(actorBadge("AGENT", vi)).toBe("Agent");
  expect(actorBadge("AGENT", en)).toBe("Agent");

  expect(render(makeEntry("job.created", { actor_type: "USER", actor: USER_ACTOR }), "vi")).toBe(
    "Nguyễn Văn An đã tạo Job.",
  );
  expect(render(makeEntry("job.created", { actor_type: "AGENT", actor: USER_ACTOR }), "en")).toBe(
    "Agent (Nguyễn Văn An) created the Job.",
  );
  expect(render(makeEntry("job.created", { actor_type: "SYSTEM", actor: null }), "vi")).toBe(
    "Hệ thống đã tạo Job.",
  );
  expect(render(makeEntry("job.created", { actor_type: "PUBLIC", actor: null }), "en")).toBe(
    "Candidate (Public Apply) created the Job.",
  );
});

test("formats all eight Job actions in Vietnamese and English", () => {
  const created = makeEntry("job.created", { after: { status: "DRAFT" } });
  expect(render(created, "vi")).toBe("Nguyễn Văn An đã tạo Job.");
  expect(render(created, "en")).toBe("Nguyễn Văn An created the Job.");

  const parsedOk = makeEntry("job.parsed", {
    actor_type: "SYSTEM",
    actor: null,
    before: { parse_status: "PENDING" },
    after: { parse_status: "SUCCEEDED", parse_error: null },
  });
  expect(render(parsedOk, "vi")).toBe("Hệ thống đã phân tích xong JD.");
  expect(render(parsedOk, "en")).toBe("System parsed the JD.");

  const parsedFailed = makeEntry("job.parsed", {
    actor_type: "SYSTEM",
    actor: null,
    before: { parse_status: "PENDING" },
    after: { parse_status: "FAILED", parse_error: "STUCK" },
  });
  expect(render(parsedFailed, "vi")).toBe("Hệ thống phân tích JD thất bại (STUCK).");
  expect(render(parsedFailed, "en")).toBe("System failed to parse the JD (STUCK).");

  const retried = makeEntry("job.parse_retried");
  expect(render(retried, "vi")).toBe("Nguyễn Văn An đã chạy lại phân tích JD.");
  expect(render(retried, "en")).toBe("Nguyễn Văn An retried parsing the JD.");

  const confirmed = makeEntry("job.criteria_confirmed", {
    after: { weights: { technical: 60, soft_skills: 10, experience: 30 } },
  });
  expect(render(confirmed, "vi")).toBe(
    "Nguyễn Văn An đã xác nhận criteria (Technical 60%, Soft Skills 10%, Experience 30%).",
  );
  expect(render(confirmed, "en")).toBe(
    "Nguyễn Văn An confirmed the criteria (Technical 60%, Soft Skills 10%, Experience 30%).",
  );

  const metadata = makeEntry("job.metadata_changed", {
    before: { location: null, apply_deadline: null },
    after: { location: "Hà Nội", apply_deadline: "2026-12-31" },
  });
  expect(render(metadata, "vi")).toBe(
    "Nguyễn Văn An đã cập nhật thông tin Job (Địa điểm, Hạn nộp hồ sơ).",
  );
  expect(render(metadata, "en")).toBe(
    "Nguyễn Văn An updated the Job details (Location, Application deadline).",
  );

  const statusChanged = makeEntry("job.status_changed", {
    before: { status: "DRAFT" },
    after: { status: "PUBLISHED", action: "publish" },
  });
  expect(render(statusChanged, "vi")).toBe(
    "Nguyễn Văn An đã chuyển trạng thái Job từ Nháp sang Đang tuyển.",
  );
  expect(render(statusChanged, "en")).toBe(
    "Nguyễn Văn An changed the Job status from Draft to Published.",
  );

  const publicOn = makeEntry("job.public_apply_changed", {
    before: { public_apply_enabled: false },
    after: { public_apply_enabled: true },
  });
  expect(render(publicOn, "vi")).toBe("Nguyễn Văn An đã bật Public Apply Link.");
  expect(render(publicOn, "en")).toBe("Nguyễn Văn An enabled the Public Apply Link.");

  const publicOff = makeEntry("job.public_apply_changed", {
    before: { public_apply_enabled: true },
    after: { public_apply_enabled: false },
  });
  expect(render(publicOff, "vi")).toBe("Nguyễn Văn An đã tắt Public Apply Link.");
  expect(render(publicOff, "en")).toBe("Nguyễn Văn An disabled the Public Apply Link.");

  const reviewers = makeEntry("job.reviewers_changed", {
    before: { user_ids: [] },
    after: { user_ids: ["u1", "u2"] },
  });
  expect(render(reviewers, "vi")).toBe("Nguyễn Văn An đã cập nhật danh sách Reviewer (2 người).");
  expect(render(reviewers, "en")).toBe("Nguyễn Văn An updated the Reviewers (2 Reviewers).");
});

test("formats CV upload, CV retry, and Application actions in Vietnamese and English", () => {
  const oneCv = makeEntry("job.cvs_uploaded", {
    after: { upload_batch_id: "b1", file_count: 1 },
  });
  expect(render(oneCv, "vi")).toBe("Nguyễn Văn An đã tải lên 1 CV.");
  expect(render(oneCv, "en")).toBe("Nguyễn Văn An uploaded 1 CV.");

  const threeCvs = makeEntry("job.cvs_uploaded", {
    after: { upload_batch_id: "b2", file_count: 3 },
  });
  expect(render(threeCvs, "vi")).toBe("Nguyễn Văn An đã tải lên 3 CV.");
  expect(render(threeCvs, "en")).toBe("Nguyễn Văn An uploaded 3 CVs.");

  const cvRetried = makeEntry("job.cv_parse_retried", {
    before: { status: "FAILED", error_code: "LLM_UNAVAILABLE" },
    after: { upload_batch_id: "b1", item_id: "i1", status: "PENDING", error_code: null },
  });
  expect(render(cvRetried, "vi")).toBe("Nguyễn Văn An đã chạy lại phân tích CV.");
  expect(render(cvRetried, "en")).toBe("Nguyễn Văn An retried parsing a CV.");

  const appUploaded = makeEntry("application.created", {
    after: {
      source: "UPLOAD",
      candidate_id: "c1",
      cv_document_id: "cv1",
      stage: "APPLIED",
    },
  });
  expect(render(appUploaded, "vi")).toBe(
    "Nguyễn Văn An đã tạo Application (Tải lên, Stage Applied).",
  );
  expect(render(appUploaded, "en")).toBe(
    "Nguyễn Văn An created the Application (Upload, Stage Applied).",
  );

  const appPublic = makeEntry("application.created", {
    actor_type: "PUBLIC",
    actor: null,
    after: {
      source: "PUBLIC_APPLY",
      candidate_id: "c2",
      cv_document_id: "cv2",
      stage: "APPLIED",
    },
  });
  expect(render(appPublic, "vi")).toBe(
    "Ứng viên (Public Apply) đã tạo Application (Public Apply, Stage Applied).",
  );
  expect(render(appPublic, "en")).toBe(
    "Candidate (Public Apply) created the Application (Public Apply, Stage Applied).",
  );

  const stageChanged = makeEntry("application.stage_changed", {
    before: { stage: "APPLIED" },
    after: { stage: "SCREENING" },
  });
  expect(render(stageChanged, "vi")).toBe(
    "Nguyễn Văn An đã chuyển Application từ Applied sang Screening.",
  );
  expect(render(stageChanged, "en")).toBe(
    "Nguyễn Văn An moved the Application from Applied to Screening.",
  );
});

test("formats scoring and application email actions in Vietnamese and English", () => {
  const scoringOne = makeEntry("job.scoring_run_started", {
    after: { scoring_run_id: "r1", application_count: 1 },
  });
  expect(render(scoringOne, "vi")).toBe(
    "Nguyễn Văn An đã khởi chạy Scoring Run cho 1 Application.",
  );
  expect(render(scoringOne, "en")).toBe("Nguyễn Văn An started a Scoring Run for 1 Application.");

  const scoringAgent = makeEntry("job.scoring_run_started", {
    actor_type: "AGENT",
    actor: USER_ACTOR,
    after: { scoring_run_id: "r2", application_count: 3 },
  });
  expect(render(scoringAgent, "vi")).toBe(
    "Agent (Nguyễn Văn An) đã khởi chạy Scoring Run cho 3 Application.",
  );
  expect(render(scoringAgent, "en")).toBe(
    "Agent (Nguyễn Văn An) started a Scoring Run for 3 Applications.",
  );

  const scoreRetried = makeEntry("application.score_retried", {
    before: { status: "FAILED", error_code: "LLM_UNAVAILABLE" },
    after: { scoring_run_id: "r1", status: "PENDING", error_code: null },
  });
  expect(render(scoreRetried, "vi")).toBe("Nguyễn Văn An đã chạy lại chấm điểm cho Application.");
  expect(render(scoreRetried, "en")).toBe("Nguyễn Văn An retried scoring the Application.");

  const scoredOk = makeEntry("application.scored", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "PENDING" },
    after: { scoring_run_id: "r1", status: "SCORED", total_score: 74.5 },
  });
  expect(render(scoredOk, "vi")).toBe("Hệ thống đã chấm điểm Application (Total 74,5).");
  expect(render(scoredOk, "en")).toBe("System scored the Application (Total 74.5).");

  const scoredFailed = makeEntry("application.scored", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "PENDING" },
    after: { scoring_run_id: "r1", status: "FAILED", error_code: "STUCK" },
  });
  expect(render(scoredFailed, "vi")).toBe("Hệ thống chấm điểm Application thất bại (STUCK).");
  expect(render(scoredFailed, "en")).toBe("System failed to score the Application (STUCK).");

  const emailSent = makeEntry("application.email_sent", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "QUEUED" },
    after: { email_id: "em1", kind: "APPLY_RECEIPT", status: "SENT" },
  });
  expect(render(emailSent, "vi")).toBe("Hệ thống đã gửi email xác nhận nhận hồ sơ.");
  expect(render(emailSent, "en")).toBe("System sent the application receipt email.");

  const emailFailed = makeEntry("application.email_failed", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "QUEUED" },
    after: { email_id: "em2", kind: "APPLY_RECEIPT", status: "FAILED" },
  });
  expect(render(emailFailed, "vi")).toBe("Hệ thống gửi email xác nhận nhận hồ sơ thất bại.");
  expect(render(emailFailed, "en")).toBe("System failed to send the application receipt email.");

  const interviewEmailSent = makeEntry("application.email_sent", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "QUEUED" },
    after: { email_id: "em3", kind: "INVITE_INTERVIEW", status: "SENT" },
  });
  expect(render(interviewEmailSent, "vi")).toBe("Hệ thống đã gửi email mời phỏng vấn.");
  expect(render(interviewEmailSent, "en")).toBe("System sent the interview invitation email.");
});

test("formats all seven Workspace, Invitation, and Member actions in Vietnamese and English", () => {
  const created = makeEntry("invitation.created", {
    after: { invitation_id: "inv1", role: "RECRUITER" },
  });
  expect(render(created, "vi")).toBe("Nguyễn Văn An đã tạo lời mời với vai trò Recruiter.");
  expect(render(created, "en")).toBe("Nguyễn Văn An created an invitation as Recruiter.");

  const revoked = makeEntry("invitation.revoked", {
    before: { role: "REVIEWER", status: "PENDING" },
    after: { invitation_id: "inv1", status: "REVOKED" },
  });
  expect(render(revoked, "vi")).toBe("Nguyễn Văn An đã thu hồi lời mời.");
  expect(render(revoked, "en")).toBe("Nguyễn Văn An revoked an invitation.");

  const accepted = makeEntry("invitation.accepted", {
    actor: { id: "u2", full_name: "Lê Thị Hoa" },
    before: { status: "PENDING" },
    after: { invitation_id: "inv2", role: "REVIEWER", status: "ACCEPTED" },
  });
  expect(render(accepted, "vi")).toBe("Lê Thị Hoa đã chấp nhận lời mời với vai trò Reviewer.");
  expect(render(accepted, "en")).toBe("Lê Thị Hoa accepted the invitation as Reviewer.");

  const emailSent = makeEntry("invitation.email_sent", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "QUEUED" },
    after: { email_id: "em1", invitation_id: "inv2", status: "SENT" },
  });
  expect(render(emailSent, "vi")).toBe("Hệ thống đã gửi email lời mời thành viên.");
  expect(render(emailSent, "en")).toBe("System sent the Member invitation email.");

  const emailFailed = makeEntry("invitation.email_failed", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "QUEUED" },
    after: { email_id: "em2", invitation_id: "inv3", status: "FAILED" },
  });
  expect(render(emailFailed, "vi")).toBe("Hệ thống gửi email lời mời thành viên thất bại.");
  expect(render(emailFailed, "en")).toBe("System failed to send the Member invitation email.");

  const roleChanged = makeEntry("member.role_changed", {
    before: { role: "REVIEWER" },
    after: { role: "COMPANY_ADMIN" },
  });
  expect(render(roleChanged, "vi")).toBe(
    "Nguyễn Văn An đã đổi vai trò thành viên từ Reviewer sang Company Admin.",
  );
  expect(render(roleChanged, "en")).toBe(
    "Nguyễn Văn An changed a Member's role from Reviewer to Company Admin.",
  );

  const memberRevoked = makeEntry("member.revoked", {
    before: { is_active: true, role: "RECRUITER" },
    after: { is_active: false },
  });
  expect(render(memberRevoked, "vi")).toBe(
    "Nguyễn Văn An đã thu hồi quyền truy cập của thành viên.",
  );
  expect(render(memberRevoked, "en")).toBe("Nguyễn Văn An revoked a Member's access.");

  const channelConnected = makeEntry("channel_connection.connected", {
    after: { channel: "FACEBOOK_PAGE", external_id: "123" },
  });
  expect(render(channelConnected, "vi")).toBe("Nguyễn Văn An đã kết nối Facebook Page.");
  expect(render(channelConnected, "en")).toBe("Nguyễn Văn An connected a Facebook Page.");

  const channelDisconnected = makeEntry("channel_connection.disconnected", {
    before: { channel: "FACEBOOK_PAGE", external_id: "123" },
  });
  expect(render(channelDisconnected, "vi")).toBe("Nguyễn Văn An đã ngắt kết nối Facebook Page.");
  expect(render(channelDisconnected, "en")).toBe("Nguyễn Văn An disconnected the Facebook Page.");

  const postCreated = makeEntry("channel_post.created", {
    after: { channel: "FACEBOOK_PAGE", external_post_id: "p1" },
  });
  expect(render(postCreated, "vi")).toBe("Nguyễn Văn An đã đăng tin tuyển dụng lên Facebook Page.");
  expect(render(postCreated, "en")).toBe("Nguyễn Văn An published a job post to Facebook Page.");
});

test("formats interview question Audit Log actions in Vietnamese and English", () => {
  const requestedUser = makeEntry("job.interview_questions_requested", {
    after: { scoring_run_id: "r1", application_count: 1 },
  });
  expect(render(requestedUser, "vi")).toBe(
    "Nguyễn Văn An đã yêu cầu sinh câu hỏi phỏng vấn cho 1 Application.",
  );
  expect(render(requestedUser, "en")).toBe(
    "Nguyễn Văn An requested interview questions for 1 Application.",
  );

  const requestedAgent = makeEntry("job.interview_questions_requested", {
    actor_type: "AGENT",
    actor: USER_ACTOR,
    after: { scoring_run_id: "r1", application_count: 4 },
  });
  expect(render(requestedAgent, "vi")).toBe(
    "Agent (Nguyễn Văn An) đã yêu cầu sinh câu hỏi phỏng vấn cho 4 Application.",
  );
  expect(render(requestedAgent, "en")).toBe(
    "Agent (Nguyễn Văn An) requested interview questions for 4 Applications.",
  );

  const retried = makeEntry("application.interview_questions_retried", {
    before: { status: "FAILED", error_code: "LLM_UNAVAILABLE" },
    after: { scoring_run_id: "r1", status: "PENDING", error_code: null },
  });
  expect(render(retried, "vi")).toBe(
    "Nguyễn Văn An đã chạy lại sinh câu hỏi phỏng vấn cho Application.",
  );
  expect(render(retried, "en")).toBe(
    "Nguyễn Văn An retried generating interview questions for the Application.",
  );

  const generatedOk = makeEntry("application.interview_questions_generated", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "PENDING" },
    after: { scoring_run_id: "r1", status: "SUCCEEDED", question_count: 4 },
  });
  expect(render(generatedOk, "vi")).toBe("Hệ thống đã sinh 4 câu hỏi phỏng vấn cho Application.");
  expect(render(generatedOk, "en")).toBe(
    "System generated 4 interview questions for the Application.",
  );

  const generatedFailed = makeEntry("application.interview_questions_generated", {
    actor_type: "SYSTEM",
    actor: null,
    before: { status: "PENDING" },
    after: { scoring_run_id: "r1", status: "FAILED", error_code: "STUCK" },
  });
  expect(render(generatedFailed, "vi")).toBe("Hệ thống sinh câu hỏi phỏng vấn thất bại (STUCK).");
  expect(render(generatedFailed, "en")).toBe(
    "System failed to generate interview questions (STUCK).",
  );
});

test("formats Rediscovery scoring Audit Log actions in Vietnamese and English", () => {
  const startedUser = makeEntry("job.rediscovery_scoring_started", {
    after: { top_k: 20, candidate_count: 12 },
  });
  expect(render(startedUser, "vi")).toBe(
    "Nguyễn Văn An đã khởi chạy chấm điểm Rediscovery cho 12 ứng viên (Top 20).",
  );
  expect(render(startedUser, "en")).toBe(
    "Nguyễn Văn An started Rediscovery scoring for 12 candidates (Top 20).",
  );

  const startedAgentSingle = makeEntry("job.rediscovery_scoring_started", {
    actor_type: "AGENT",
    actor: USER_ACTOR,
    after: { top_k: 5, candidate_count: 1 },
  });
  expect(render(startedAgentSingle, "vi")).toBe(
    "Agent (Nguyễn Văn An) đã khởi chạy chấm điểm Rediscovery cho 1 ứng viên (Top 5).",
  );
  expect(render(startedAgentSingle, "en")).toBe(
    "Agent (Nguyễn Văn An) started Rediscovery scoring for 1 candidate (Top 5).",
  );

  const retried = makeEntry("job.rediscovery_score_retried", {
    before: { status: "FAILED", error_code: "LLM_UNAVAILABLE" },
    after: { candidate_id: "c-1", status: "PENDING", error_code: null },
  });
  expect(render(retried, "vi")).toBe(
    "Nguyễn Văn An đã chạy lại chấm điểm Rediscovery cho một ứng viên.",
  );
  expect(render(retried, "en")).toBe("Nguyễn Văn An retried Rediscovery scoring for a candidate.");
});

test("formats Campaign Job actions in Vietnamese and English", () => {
  const started = makeEntry("job.campaign_started", { after: { target_count: 5 } });
  expect(render(started, "vi")).toBe(
    "Nguyễn Văn An đã khởi chạy Campaign Smart Recruitment Agent (mục tiêu: 5).",
  );
  expect(render(started, "en")).toBe(
    "Nguyễn Văn An started a Smart Recruitment Agent Campaign (target: 5).",
  );

  const checkpoint = makeEntry("job.campaign_checkpoint_reached", {
    actor_type: "AGENT",
    actor: USER_ACTOR,
    after: { proposal_count: 3, escalation: false },
  });
  expect(render(checkpoint, "vi")).toBe(
    "Agent (Nguyễn Văn An) đã dừng Campaign tại Checkpoint (3 đề xuất).",
  );
  expect(render(checkpoint, "en")).toBe(
    "Agent (Nguyễn Văn An) paused the Campaign at Checkpoint (3 proposals).",
  );

  const escalated = makeEntry("job.campaign_checkpoint_reached", {
    actor_type: "AGENT",
    actor: USER_ACTOR,
    after: { proposal_count: 0, escalation: true },
  });
  expect(render(escalated, "vi")).toBe(
    "Agent (Nguyễn Văn An) đã dừng Campaign tại Checkpoint (Escalation).",
  );
  expect(render(escalated, "en")).toBe(
    "Agent (Nguyễn Văn An) paused the Campaign at Checkpoint (Escalation).",
  );

  const cancelled = makeEntry("job.campaign_cancelled");
  expect(render(cancelled, "vi")).toBe("Nguyễn Văn An đã hủy Campaign.");
  expect(render(cancelled, "en")).toBe("Nguyễn Văn An cancelled the Campaign.");

  const approved = makeEntry("job.campaign_approved", {
    after: { shortlisted_count: 2, rediscovery_added_count: 1 },
  });
  expect(render(approved, "vi")).toBe(
    "Nguyễn Văn An đã phê duyệt Campaign (2 vào Shortlist, 1 từ Talent Pool).",
  );
  expect(render(approved, "en")).toBe(
    "Nguyễn Văn An approved the Campaign (2 shortlisted, 1 added from Talent Pool).",
  );

  const revised = makeEntry("job.campaign_revised", { after: { revision_count: 2 } });
  expect(render(revised, "vi")).toBe(
    "Nguyễn Văn An đã yêu cầu chạy lại Campaign (lượt chỉnh sửa 2).",
  );
  expect(render(revised, "en")).toBe("Nguyễn Văn An requested a Campaign revision (round 2).");

  const rejected = makeEntry("job.campaign_rejected");
  expect(render(rejected, "vi")).toBe(
    "Nguyễn Văn An đã từ chối Campaign, không thay đổi dữ liệu ATS.",
  );
  expect(render(rejected, "en")).toBe("Nguyễn Văn An rejected the Campaign with no ATS changes.");

  const expired = makeEntry("job.campaign_expired", {
    actor_type: "SYSTEM",
    actor: null,
    after: { reason: "CHECKPOINT_EXPIRED" },
  });
  expect(render(expired, "vi")).toBe(
    "Hệ thống đã tự động đóng Checkpoint do quá hạn 14 ngày không có quyết định.",
  );
  expect(render(expired, "en")).toBe(
    "System expired the Campaign Checkpoint after 14 days without a decision.",
  );

  const failed = makeEntry("job.campaign_failed", {
    actor_type: "SYSTEM",
    actor: null,
    after: { error_code: "COST_CAP_EXCEEDED" },
  });
  expect(render(failed, "vi")).toBe("Hệ thống đã dừng Campaign do lỗi (COST_CAP_EXCEEDED).");
  expect(render(failed, "en")).toBe(
    "System stopped the Campaign with an error (COST_CAP_EXCEEDED).",
  );
});
