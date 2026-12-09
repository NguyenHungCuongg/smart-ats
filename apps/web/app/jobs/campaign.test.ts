import { expect, test } from "vitest";

import {
  CAMPAIGN_COST_CAP_DEFAULT,
  CAMPAIGN_COST_CAP_MAX,
  CAMPAIGN_TARGET_DEFAULT,
  CAMPAIGN_TARGET_MAX,
  CAMPAIGN_TARGET_MIN,
  campaignCancelError,
  campaignPhaseIndex,
  campaignStartError,
  isCampaignActive,
  isCampaignEventForJob,
  isCampaignRunning,
  knownCampaignErrorCode,
  knownCampaignTool,
  parseCostCapUsd,
  parseTargetCount,
} from "./campaign";

test("classifies active, running, and phase index across all Campaign statuses", () => {
  expect(isCampaignActive("PLANNING")).toBe(true);
  expect(isCampaignActive("EXECUTING")).toBe(true);
  expect(isCampaignActive("REFLECTING")).toBe(true);
  expect(isCampaignActive("AWAITING_DECISION")).toBe(true);
  expect(isCampaignActive("APPROVED")).toBe(false);
  expect(isCampaignActive("REJECTED")).toBe(false);
  expect(isCampaignActive("FAILED")).toBe(false);
  expect(isCampaignActive("CANCELLED")).toBe(false);

  expect(isCampaignRunning("PLANNING")).toBe(true);
  expect(isCampaignRunning("EXECUTING")).toBe(true);
  expect(isCampaignRunning("REFLECTING")).toBe(true);
  expect(isCampaignRunning("AWAITING_DECISION")).toBe(false);
  expect(isCampaignRunning("CANCELLED")).toBe(false);

  expect(campaignPhaseIndex("PLANNING")).toBe(0);
  expect(campaignPhaseIndex("EXECUTING")).toBe(1);
  expect(campaignPhaseIndex("REFLECTING")).toBe(2);
  expect(campaignPhaseIndex("AWAITING_DECISION")).toBe(3);
  expect(campaignPhaseIndex("FAILED")).toBe(-1);
});

test("validates and clamps target count and cost cap inputs", () => {
  expect(parseTargetCount("5")).toBe(5);
  expect(parseTargetCount("0")).toBe(CAMPAIGN_TARGET_MIN);
  expect(parseTargetCount("99")).toBe(CAMPAIGN_TARGET_MAX);
  expect(parseTargetCount("abc")).toBe(CAMPAIGN_TARGET_DEFAULT);

  expect(parseCostCapUsd("")).toBe(CAMPAIGN_COST_CAP_DEFAULT);
  expect(parseCostCapUsd("-1")).toBe(CAMPAIGN_COST_CAP_DEFAULT);
  expect(parseCostCapUsd("3.456")).toBe(3.46);
  expect(parseCostCapUsd("5000")).toBe(CAMPAIGN_COST_CAP_MAX);
});

test("maps SSE events, API error codes, and known tools/error codes", () => {
  expect(isCampaignEventForJob({ job_id: "job-1", status: "EXECUTING" }, "job-1")).toBe(true);
  expect(isCampaignEventForJob({ job_id: "job-2", status: "EXECUTING" }, "job-1")).toBe(false);
  expect(isCampaignEventForJob(null, "job-1")).toBe(false);

  expect(campaignStartError(402)).toBe("budgetExceeded");
  expect(campaignStartError(409)).toBe("conflict");
  expect(campaignStartError(503)).toBe("unpricedModel");
  expect(campaignStartError(422)).toBe("invalid");
  expect(campaignStartError(500)).toBe("failed");

  expect(campaignCancelError(409)).toBe("conflict");
  expect(campaignCancelError(500)).toBe("failed");

  expect(knownCampaignTool("run_scoring")).toBe("run_scoring");
  expect(knownCampaignTool("rediscover_candidates")).toBe("rediscover_candidates");
  expect(knownCampaignTool("simulate_criteria_change")).toBe("simulate_criteria_change");
  expect(knownCampaignTool("change_stage")).toBeNull();

  expect(knownCampaignErrorCode("COST_CAP_EXCEEDED")).toBe("COST_CAP_EXCEEDED");
  expect(knownCampaignErrorCode("UNKNOWN_ERROR")).toBeNull();
  expect(knownCampaignErrorCode(null)).toBeNull();
});
