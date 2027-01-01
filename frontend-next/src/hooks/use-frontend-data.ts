"use client";

import { useEffect, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";

import { api, getMyProfile } from "@/lib/api";
import type { AuthUser, SocialLinks } from "@/lib/api";
import {
  AdminAuditLog,
  AdminCampaign,
  AdminDonation,
  CampaignAuditReport,
  CampaignOverview,
  CampaignPublicStats,
  UserOverview,
  AdminKYCSubmission,
  AdminOrgVerification,
  AdminModerationReport,
  AdminPayoutOverview,
  AdminSystemStats,
  GrowthMetrics,
  AdminTransaction,
  AdminTransactionSummary,
  AdminUserOverview,
  BootstrapResponse,
  CampaignAlias,
  CampaignDiscoveryItem,
  CampaignImage,
  CampaignGoal,
  CampaignReview,
  CampaignUpdate,
  CampaignWithdrawalSummaryResponse,
  CampaignWithdrawalResponse,
  WithdrawalPendingApprovalResponse,
  CommissionSummary,
  CommissionSourceItem,
  AdminCommissionWithdrawalResponse,
  AdminSearchResponse,
  CountsResponse,
  FilterOptionsResponse,
  FeeChangeList,
  FeeComparison,
  FeeRail,
  FeesResponse,
  HomeFeedResponse,
  KYCStatusResponse,
  ClassBoard,
  Organization,
  OrganizationInvitation,
  OrganizationType,
  SpendingSummary,
  WithdrawalRequest,
  Proof,
  PublicCampaignImage,
  PublicDonation,
  FollowedProfile,
  HandleAvailability,
  RecurringDonation,
  RecurringDonationListResponse,
} from "@/types/frontend";

export function useBootstrap() {
  return useQuery({
    queryKey: ["bootstrap"],
    queryFn: async () => {
      const response = await api.get<BootstrapResponse>("/utils/frontend/v1/bootstrap");
      return response.data;
    },
  });
}

export function useHomeFeed() {
  return useQuery({
    queryKey: ["home-feed"],
    queryFn: async () => {
      const response = await api.get<HomeFeedResponse>("/utils/frontend/v1/home-feed");
      return response.data;
    },
  });
}

export function useFilterOptions() {
  return useQuery({
    queryKey: ["filter-options"],
    queryFn: async () => {
      const response = await api.get<FilterOptionsResponse>(
        "/utils/frontend/v1/filter-options",
      );
      return response.data;
    },
  });
}

export function useCounts(enabled = true) {
  return useQuery({
    queryKey: ["counts"],
    enabled,
    queryFn: async () => {
      const response = await api.get<CountsResponse>("/utils/frontend/v1/counts");
      return response.data;
    },
  });
}

export function useSessionProfile(enabled = true) {
  return useQuery({
    queryKey: ["session", "me"],
    enabled,
    retry: false,
    queryFn: getMyProfile,
  });
}

export function useMyCampaigns(enabled = true) {
  return useQuery({
    queryKey: ["my-campaigns"],
    enabled,
    queryFn: async () => {
      const response = await api.get<CampaignDiscoveryItem[]>("/campaigns/me");
      return response.data;
    },
  });
}

export function usePublicCampaignDiscovery() {
  return useQuery({
    queryKey: ["public-campaigns"],
    queryFn: async () => {
      const response = await api.get<CampaignDiscoveryItem[]>("/utils/frontend/v1/campaign-cards");
      return response.data;
    },
  });
}

export function usePopularCampaignTags(limit = 20) {
  return useQuery({
    queryKey: ["popular-campaign-tags", limit],
    queryFn: async () => {
      const response = await api.get<Array<{ tag: string; count: number }>>("/campaigns/tags", { params: { limit } });
      return response.data;
    },
    staleTime: 5 * 60 * 1000,
  });
}

export function useUpdateCampaignClassification() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, category, tags }: { slug: string; category: string | null; tags: string[] }) => {
      const response = await api.patch<CampaignDiscoveryItem>(`/campaigns/${slug}/classification`, { category, tags });
      return response.data;
    },
    onSuccess: () => {
      for (const key of ["my-campaigns", "public-campaigns", "campaign-detail", "admin-campaigns", "admin-campaign-detail", "popular-campaign-tags"]) {
        queryClient.invalidateQueries({ queryKey: [key] });
      }
    },
  });
}

export function usePublicCampaignReviews(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["public-campaign-reviews", slug],
    enabled: enabled && Boolean(slug),
    queryFn: async () => {
      const response = await api.get<CampaignReview[]>(`/reviews/campaigns/${slug}`);
      return response.data;
    },
  });
}

export function usePublicCampaignImages(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["public-campaign-images", slug],
    enabled: enabled && Boolean(slug),
    queryFn: async () => {
      const response = await api.get<PublicCampaignImage[]>(`/uploads/campaigns/${slug}/images`);
      return response.data;
    },
  });
}

export function useCampaignGoals(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-goals", slug],
    enabled: enabled && Boolean(slug),
    queryFn: async () => {
      const response = await api.get<CampaignGoal[]>(`/goals/campaigns/${slug}`);
      return response.data;
    },
  });
}

export function useManageCampaignGoals(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["manage-campaign-goals", slug],
    enabled: enabled && Boolean(slug),
    queryFn: async () => {
      const response = await api.get<CampaignGoal[]>(`/goals/campaigns/${slug}/manage`);
      return response.data;
    },
  });
}

export function useCreateCampaignGoal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, payload }: { slug: string; payload: Partial<CampaignGoal> }) => {
      const response = await api.post<CampaignGoal>(`/goals/campaigns/${slug}`, payload);
      return response.data;
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["manage-campaign-goals", slug] });
      queryClient.invalidateQueries({ queryKey: ["campaign-goals", slug] });
    },
  });
}

export function useUpdateCampaignGoal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ goalId, payload }: { goalId: number; payload: Partial<CampaignGoal>; slug?: string }) => {
      const response = await api.put<CampaignGoal>(`/goals/${goalId}`, payload);
      return response.data;
    },
    onSuccess: (_, { slug }) => {
      if (slug) {
        queryClient.invalidateQueries({ queryKey: ["manage-campaign-goals", slug] });
        queryClient.invalidateQueries({ queryKey: ["campaign-goals", slug] });
      } else {
        queryClient.invalidateQueries({ queryKey: ["manage-campaign-goals"] });
      }
    },
  });
}

export function useSubmitCampaignReview() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      slug,
      rating,
      comment,
      donor_name,
    }: {
      slug: string;
      rating: number;
      comment: string;
      donor_name?: string;
    }) => {
      const response = await api.post<CampaignReview>(`/reviews/campaigns/${slug}`, {
        rating,
        comment,
        ...(donor_name && { donor_name }),
      });
      return response.data;
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["public-campaign-reviews", slug] });
    },
  });
}

export function useAdminCampaigns(enabled = true) {
  return useQuery({
    queryKey: ["admin-campaigns"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminCampaign[]>("/admin/campaigns");
      return response.data;
    },
  });
}

export function useAdminCampaignDetail(campaignId?: number, enabled = true) {
  return useQuery({
    queryKey: ["admin-campaign-detail", campaignId],
    enabled: enabled && !!campaignId,
    queryFn: async () => {
      const response = await api.get<AdminCampaign>(`/admin/campaigns/${campaignId}`);
      return response.data;
    },
  });
}

export function useAdminUsers(enabled = true) {
  return useQuery({
    queryKey: ["admin-users"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminUserOverview[]>("/admin/users/overview");
      return response.data;
    },
  });
}

export function useAdminUserDetail(userId?: number, enabled = true) {
  return useQuery({
    queryKey: ["admin-user-detail", userId],
    enabled: enabled && !!userId,
    queryFn: async () => {
      const response = await api.get<AdminUserOverview>(`/admin/users/${userId}`);
      return response.data;
    },
  });
}

export function useUpdateAdminUserStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ userId, status }: { userId: number; status: "ACTIVE" | "SUSPENDED" }) => {
      const response = await api.patch<AdminUserOverview>(`/admin/users/${userId}/status`, null, {
        params: { status },
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-users"] });
      queryClient.invalidateQueries({ queryKey: ["admin-system-stats"] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
    },
  });
}

export function useAdminUpdateUser() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      userId,
      payload,
    }: {
      userId: number;
      payload: {
        full_name?: string;
        email?: string;
        wave_number?: string;
        role?: string;
        is_active?: boolean;
        kyc_status?: string;
      };
    }) => {
      const response = await api.patch<AuthUser>(`/admin/users/${userId}`, payload);
      return response.data;
    },
    onSuccess: (_, { userId }) => {
      queryClient.invalidateQueries({ queryKey: ["admin-users"] });
      queryClient.invalidateQueries({ queryKey: ["admin-user-detail", userId] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
    },
  });
}

export function useUpdateMyProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload: {
      full_name?: string;
      bio?: string;
      location?: string;
      social_links?: SocialLinks;
      show_supported_campaigns?: boolean;
      handle?: string;
      favorite_causes?: string[];
      account_purpose?: string;
      email?: string;
      wave_number?: string;
      current_password?: string;
      new_password?: string;
    }) => {
      const response = await api.patch<AuthUser>("/auth/me", payload);
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["session-profile"] });
      queryClient.invalidateQueries({ queryKey: ["session", "me"] });
    },
  });
}

export function useAdminModerationQueue(enabled = true, statusFilter?: string) {
  return useQuery({
    queryKey: ["admin-moderation-queue", statusFilter ?? "OPEN"],
    enabled,
    queryFn: async () => {
      // Empty string bypasses the backend's default OPEN filter → returns all reports
      const filter = !statusFilter || statusFilter === "ALL" ? "" : statusFilter;
      const response = await api.get<AdminModerationReport[]>(`/moderation/reports/queue?status_filter=${filter}`);
      return response.data;
    },
  });
}

export function useSubmitModerationReport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      reportedEntityType,
      reportedEntityId,
      campaignId,
      reason,
      description,
    }: {
      reportedEntityType: "CAMPAIGN" | "REVIEW" | "USER" | "UPDATE";
      reportedEntityId: number;
      campaignId?: number | null;
      reason: "SCAM" | "INAPPROPRIATE_CONTENT" | "HATE_SPEECH" | "FALSE_INFORMATION" | "HARASSMENT" | "SPAM" | "OTHER";
      description: string;
    }) => {
      const response = await api.post("/moderation/reports", {
        reported_entity_type: reportedEntityType,
        reported_entity_id: reportedEntityId,
        campaign_id: campaignId ?? null,
        reason,
        description,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-moderation-queue"] });
    },
  });
}

export function useAdminTransactions(enabled = true) {
  return useQuery({
    queryKey: ["admin-transactions"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminTransaction[]>("/admin/reports/transactions", {
        params: { limit: 200 },
      });
      return response.data;
    },
  });
}

export function useAdminFinancialSummary(enabled = true) {
  return useQuery({
    queryKey: ["admin-financial-summary"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminTransactionSummary>("/admin/reports/summary");
      return response.data;
    },
  });
}

export function useAdminCampaignFinancialReport(campaignId?: number, enabled = true) {
  return useQuery({
    queryKey: ["admin-campaign-financial-summary", campaignId],
    enabled: enabled && typeof campaignId === "number" && campaignId > 0,
    queryFn: async () => {
      const response = await api.get<AdminTransactionSummary>(`/admin/reports/campaign/${campaignId}`);
      return response.data;
    },
  });
}

export function useAdminPayoutsOverview(enabled = true) {
  return useQuery({
    queryKey: ["admin-payouts-overview"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminPayoutOverview[]>("/admin/payouts/overview", {
        params: { limit: 100 },
      });
      return response.data;
    },
  });
}

export function useAdminSystemStats(enabled = true) {
  return useQuery({
    queryKey: ["admin-system-stats"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminSystemStats>("/admin/system/stats");
      return response.data;
    },
  });
}

/** A short-lived signed link for a stored file. Private files (KYC documents)
 * can't be loaded from their stored URL; the API signs a link only for
 * whoever may see the file. Links last 5 minutes, so refresh a little sooner. */
export function usePresignedMedia(url?: string | null) {
  return useQuery({
    queryKey: ["presigned-media", url],
    enabled: !!url,
    staleTime: 4 * 60 * 1000,
    refetchInterval: 4 * 60 * 1000,
    queryFn: async () => (await api.get<{ url: string }>("/media/presign", { params: { url } })).data.url,
  });
}

export function useUnverifiedEmailSummary() {
  return useQuery({
    queryKey: ["admin-unverified-email-summary"],
    queryFn: async () => (await api.get<{ unverified: number; emailed_recently: number; will_send: number }>("/admin/users/unverified-email-summary")).data,
  });
}

export function useSendVerificationEmails() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => (await api.post<{ queued: number }>("/admin/users/send-verification-emails")).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-unverified-email-summary"] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
    },
  });
}

export function useSendVerificationEmail() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (userId: number) => (await api.post<{ sent: boolean; email: string }>(`/admin/users/${userId}/send-verification-email`)).data,
    onSuccess: (_, userId) => {
      queryClient.invalidateQueries({ queryKey: ["admin-user-overview", userId] });
      queryClient.invalidateQueries({ queryKey: ["admin-unverified-email-summary"] });
    },
  });
}

export function useAdminCampaignOverview(campaignId?: number) {
  return useQuery({
    queryKey: ["admin-campaign-overview", campaignId],
    enabled: !!campaignId,
    queryFn: async () => (await api.get<CampaignOverview>(`/admin/campaigns/${campaignId}/overview`)).data,
  });
}

export function useAdminUserOverview(userId?: number) {
  return useQuery({
    queryKey: ["admin-user-overview", userId],
    enabled: !!userId,
    queryFn: async () => (await api.get<UserOverview>(`/admin/users/${userId}/overview`)).data,
  });
}

export function useCampaignPublicStats(slug?: string) {
  return useQuery({
    queryKey: ["campaign-public-stats", slug],
    enabled: !!slug,
    queryFn: async () => (await api.get<CampaignPublicStats>(`/campaigns/${slug}/stats`)).data,
  });
}

export function useAdminGrowthMetrics(months = 12, enabled = true) {
  return useQuery({
    queryKey: ["admin-growth-metrics", months],
    enabled,
    queryFn: async () => {
      const response = await api.get<GrowthMetrics>("/admin/growth", { params: { months } });
      return response.data;
    },
  });
}

export function useAdminAuditLogs(enabled = true) {
  return useQuery({
    queryKey: ["admin-audit-logs"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminAuditLog[]>("/admin/audit-logs", {
        params: { limit: 100 },
      });
      return response.data;
    },
  });
}

// ===== KYC Queries & Mutations =====

export function useKYCStatus(userKey?: number | string, enabled = true) {
  return useQuery({
    queryKey: ["kyc-status", userKey ?? "anonymous"],
    enabled: enabled && userKey !== undefined,
    queryFn: async () => {
      const response = await api.get<KYCStatusResponse>("/kyc/status");
      return response.data;
    },
  });
}

export function useAdminKYCQueue(enabled = true) {
  return useQuery({
    queryKey: ["admin-kyc-queue"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminKYCSubmission[]>("/admin/kyc/queue");
      return response.data;
    },
  });
}

export function useAdminKYCDetail(submissionId?: number, enabled = true) {
  return useQuery({
    queryKey: ["admin-kyc-detail", submissionId],
    enabled: enabled && !!submissionId,
    queryFn: async () => {
      const response = await api.get<AdminKYCSubmission>(`/admin/kyc/${submissionId}`);
      return response.data;
    },
  });
}

export function useApproveKYC() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (submissionId: number) => {
      const response = await api.post<AdminKYCSubmission>(`/admin/kyc/${submissionId}/approve`);
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-kyc-queue"] });
      queryClient.invalidateQueries({ queryKey: ["admin-users"] });
      queryClient.invalidateQueries({ queryKey: ["admin-system-stats"] });
    },
  });
}

export function useRejectKYC() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ submissionId, reason }: { submissionId: number; reason: string }) => {
      const response = await api.post<AdminKYCSubmission>(`/admin/kyc/${submissionId}/reject`, {
        rejection_reason: reason,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-kyc-queue"] });
      queryClient.invalidateQueries({ queryKey: ["admin-users"] });
      queryClient.invalidateQueries({ queryKey: ["admin-system-stats"] });
    },
  });
}

export function useSubmitKYC() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (formData: FormData) => {
      const response = await api.post<KYCStatusResponse>("/kyc/submit", formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["kyc-status"] });
    },
  });
}

// ===== Organization profiles & verification =====

export type OrganizationInput = {
  name: string;
  org_type: OrganizationType;
  region?: string | null;
  village?: string | null;
  description?: string | null;
  representative_role?: string | null;
};

function invalidateOrganizations(queryClient: ReturnType<typeof useQueryClient>) {
  queryClient.invalidateQueries({ queryKey: ["my-organizations"] });
}

export function useMyOrganizations(enabled = true) {
  return useQuery({
    queryKey: ["my-organizations"],
    enabled,
    queryFn: async () => {
      const response = await api.get<Organization[]>("/organizations/me");
      return response.data;
    },
  });
}

export function useCreateOrganization() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload: OrganizationInput) => {
      const response = await api.post<Organization>("/organizations", payload);
      return response.data;
    },
    onSuccess: () => invalidateOrganizations(queryClient),
  });
}

export function useUpdateOrganization() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, ...payload }: Partial<OrganizationInput> & { id: number; approval_threshold?: number | null }) => {
      const response = await api.patch<Organization>(`/organizations/${id}`, payload);
      return response.data;
    },
    onSuccess: () => invalidateOrganizations(queryClient),
  });
}

export function useUploadOrganizationLogo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, file }: { id: number; file: File }) => {
      const fd = new FormData();
      fd.append("file", file);
      const response = await api.post<Organization>(`/organizations/${id}/logo`, fd, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: () => invalidateOrganizations(queryClient),
  });
}

function invalidateSession(queryClient: ReturnType<typeof useQueryClient>) {
  queryClient.invalidateQueries({ queryKey: ["session", "me"] });
}

/** Upload a profile photo ("avatar") or profile banner ("cover"). */
export function useUploadProfileImage(kind: "avatar" | "cover") {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      const response = await api.post<AuthUser>(`/auth/me/${kind}`, fd, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: () => invalidateSession(queryClient),
  });
}

export function useRemoveProfileImage(kind: "avatar" | "cover") {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => (await api.delete<AuthUser>(`/auth/me/${kind}`)).data,
    onSuccess: () => invalidateSession(queryClient),
  });
}

export function useCampaignSupporters(slug: string | undefined, limit = 10) {
  return useQuery({
    queryKey: ["campaign-supporters", slug, limit],
    enabled: Boolean(slug),
    queryFn: async () => (await api.get<PublicDonation[]>(`/campaigns/${slug}/donations`, { params: { limit } })).data,
  });
}

export function useFollowProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ userId, follow }: { userId: number; follow: boolean }) => {
      if (follow) await api.post(`/profiles/${userId}/follow`);
      else await api.delete(`/profiles/${userId}/follow`);
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["my-following"] }),
  });
}

export function useMyFollowing(enabled = true) {
  return useQuery({
    queryKey: ["my-following"],
    enabled,
    queryFn: async () => (await api.get<FollowedProfile[]>("/profiles/me/following")).data,
  });
}

/** Live availability for the handle picker; pass the debounced, normalized value. */
export function useHandleAvailability(handle: string) {
  return useQuery({
    queryKey: ["handle-available", handle],
    enabled: handle.length > 0,
    staleTime: 30_000,
    queryFn: async () => (await api.get<HandleAvailability>("/profiles/handle-available", { params: { handle } })).data,
  });
}

export function useSubmitOrgVerification() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, formData }: { id: number; formData: FormData }) => {
      const response = await api.post<Organization>(`/organizations/${id}/verification`, formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: () => invalidateOrganizations(queryClient),
  });
}

export function useMyOrganizationInvitations(enabled = true) {
  return useQuery({
    queryKey: ["my-organization-invitations"],
    enabled,
    queryFn: async () => {
      const response = await api.get<OrganizationInvitation[]>("/organizations/invitations/me");
      return response.data;
    },
  });
}

export function useRespondToInvitation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ memberId, accept }: { memberId: number; accept: boolean }) => {
      await api.post(`/organizations/invitations/${memberId}/${accept ? "accept" : "decline"}`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["my-organization-invitations"] });
      invalidateOrganizations(queryClient);
      queryClient.invalidateQueries({ queryKey: ["my-campaigns"] });
    },
  });
}

export function useInviteOrganizationMember() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, identifier, title }: { id: number; identifier: string; title?: string }) => {
      const response = await api.post<Organization>(`/organizations/${id}/members`, { identifier, title });
      return response.data;
    },
    onSuccess: () => invalidateOrganizations(queryClient),
  });
}

export function useRemoveOrganizationMember() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, memberId }: { id: number; memberId: number }) => {
      await api.delete(`/organizations/${id}/members/${memberId}`);
    },
    onSuccess: () => {
      invalidateOrganizations(queryClient);
      queryClient.invalidateQueries({ queryKey: ["my-campaigns"] });
    },
  });
}

export function useWithdrawalRequests(campaignId?: number, enabled = true) {
  return useQuery({
    queryKey: ["withdrawal-requests", campaignId],
    enabled: enabled && !!campaignId,
    queryFn: async () => {
      const response = await api.get<WithdrawalRequest[]>("/payments/withdrawal-requests", { params: { campaign_id: campaignId } });
      return response.data;
    },
  });
}

export function useDecideWithdrawalRequest() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ requestId, action, note }: { requestId: number; action: "approve" | "reject" | "cancel"; note?: string }) => {
      const response = await api.post(`/payments/withdrawal-requests/${requestId}/${action}`, action === "reject" ? { note } : undefined);
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["withdrawal-requests"] });
      queryClient.invalidateQueries({ queryKey: ["campaign-withdrawal-summary"] });
    },
  });
}

export function useCampaignClassBoard(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["class-board", slug],
    enabled: enabled && !!slug,
    queryFn: async () => {
      const response = await api.get<ClassBoard>(`/campaigns/${slug}/class-board`);
      return response.data;
    },
  });
}

export function useCampaignSpending(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-spending", slug],
    enabled: enabled && !!slug,
    queryFn: async () => {
      const response = await api.get<SpendingSummary>(`/campaigns/${slug}/spending`);
      return response.data;
    },
  });
}

export function useAdminOrgVerificationQueue(statusFilter?: string, enabled = true) {
  return useQuery({
    queryKey: ["admin-org-verifications", statusFilter ?? "PENDING"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminOrgVerification[]>("/admin/org-verifications", {
        params: statusFilter ? { status: statusFilter } : undefined,
      });
      return response.data;
    },
  });
}

export function useAdminOrgVerificationDetail(submissionId?: number, enabled = true) {
  return useQuery({
    queryKey: ["admin-org-verification", submissionId],
    enabled: enabled && !!submissionId,
    queryFn: async () => {
      const response = await api.get<AdminOrgVerification>(`/admin/org-verifications/${submissionId}`);
      return response.data;
    },
  });
}

export function useDecideOrgVerification() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ submissionId, approve, reason }: { submissionId: number; approve: boolean; reason?: string }) => {
      const response = approve
        ? await api.post<AdminOrgVerification>(`/admin/org-verifications/${submissionId}/approve`)
        : await api.post<AdminOrgVerification>(`/admin/org-verifications/${submissionId}/reject`, { rejection_reason: reason });
      return response.data;
    },
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ["admin-org-verifications"] });
      queryClient.setQueryData(["admin-org-verification", data.id], data);
    },
  });
}

// ===== Donation Queries & Mutations =====

export function useAdminPendingDonations(enabled = true) {
  return useQuery({
    queryKey: ["admin-pending-donations"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminDonation[]>("/admin/donations/pending", {
        params: { limit: 100 },
      });
      return response.data;
    },
  });
}

export function useAdminSuccessfulDonations(enabled = true) {
  return useQuery({
    queryKey: ["admin-successful-donations"],
    enabled,
    queryFn: async () => {
      const response = await api.get<AdminDonation[]>("/admin/donations/successful", {
        params: { limit: 100 },
      });
      return response.data;
    },
  });
}

export function useApproveDonation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (clientReference: string) => {
      const response = await api.post<AdminDonation>(
        `/payments/admin/donations/${clientReference}/approve`,
        {},
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-pending-donations"] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
      queryClient.invalidateQueries({ queryKey: ["admin-financial-summary"] });
    },
  });
}

export function useRejectDonation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      clientReference,
      reason,
    }: {
      clientReference: string;
      reason: string;
    }) => {
      const response = await api.post<AdminDonation>(
        `/payments/admin/donations/${clientReference}/reject`,
        { reason },
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-pending-donations"] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
      queryClient.invalidateQueries({ queryKey: ["admin-financial-summary"] });
    },
  });
}

export function useCampaignMoneyAudit() {
  return useQuery({
    queryKey: ["admin-campaign-money-audit"],
    queryFn: async () => {
      const response = await api.get<CampaignAuditReport>("/admin/reconciliation/campaigns");
      return response.data;
    },
  });
}

export function useGatewayWalletBalance() {
  return useQuery({
    queryKey: ["admin-gateway-wallet-balance"],
    retry: false,
    queryFn: async () => {
      const response = await api.get<{ data?: { available_balance?: string } }>("/admin/gateway/balance");
      const raw = response.data.data?.available_balance;
      return raw === undefined ? null : Number(raw);
    },
  });
}

export function useCorrectCampaignTotal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ campaignId, expectedCurrent, reason }: { campaignId: number; expectedCurrent: number; reason: string }) => {
      const response = await api.post<{ previous: number; corrected: number; goal_changes: string[] }>(
        `/admin/reconciliation/campaigns/${campaignId}/correct`,
        { expected_current: expectedCurrent, reason },
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-campaign-money-audit"] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
      queryClient.invalidateQueries({ queryKey: ["admin-financial-summary"] });
    },
  });
}

export function useWriteOffOverdraft() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ campaignId, expectedBalance, reason }: { campaignId: number; expectedBalance: number; reason: string }) => {
      const response = await api.post<{ written_off: number; previous_balance: number }>(
        `/admin/reconciliation/campaigns/${campaignId}/write-off`,
        { expected_balance: expectedBalance, reason },
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-campaign-money-audit"] });
      queryClient.invalidateQueries({ queryKey: ["admin-audit-logs"] });
      queryClient.invalidateQueries({ queryKey: ["admin-commissions-summary"] });
    },
  });
}

// ===== Campaign Image Mutations =====

export function useUploadCampaignImage() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, formData }: { slug: string; formData: FormData }) => {
      const response = await api.post(`/uploads/campaigns/${slug}/images`, formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-images", slug] });
    },
  });
}

export function useDeleteCampaignImage() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, fileName }: { slug: string; fileName: string }) => {
      await api.delete(`/uploads/campaigns/${slug}/images/${fileName}`);
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-images", slug] });
    },
  });
}

export function useCampaignImages(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-images", slug],
    enabled: enabled && !!slug,
    queryFn: async () => {
      const response = await api.get<CampaignImage[]>(`/uploads/campaigns/${slug}/images`);
      return response.data;
    },
  });
}

// ===== Campaign Alias Mutations =====

export function useCreateCampaignAlias() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      campaignId,
      shortCode,
    }: {
      campaignId: number;
      shortCode: string;
    }) => {
      const response = await api.post<CampaignAlias>(`/aliases/campaigns/${campaignId}`, {
        short_code: shortCode,
      });
      return response.data;
    },
    onSuccess: (_, { campaignId }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-aliases", campaignId] });
    },
  });
}

export function useDeleteCampaignAlias() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ campaignId, aliasId }: { campaignId: number; aliasId: number }) => {
      await api.delete(`/aliases/campaigns/${campaignId}/${aliasId}`);
    },
    onSuccess: (_, { campaignId }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-aliases", campaignId] });
    },
  });
}

export function useCampaignAliases(campaignId?: number, enabled = true) {
  return useQuery({
    queryKey: ["campaign-aliases", campaignId],
    enabled: enabled && !!campaignId,
    queryFn: async () => {
      const response = await api.get<CampaignAlias[]>(
        `/aliases/campaigns/${campaignId}`,
      );
      return response.data;
    },
  });
}

// ===== Moderation Mutations =====

export function useResolveModerationReport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      reportId,
      action,
      note,
      status = "RESOLVED",
    }: {
      reportId: number;
      action?: string;
      note?: string;
      status?: "RESOLVED" | "DISMISSED";
    }) => {
      const response = await api.post<AdminModerationReport>(
        `/moderation/reports/${reportId}/resolve`,
        {
          status,
          action_taken: action ?? null,
          moderation_note: note,
        },
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-moderation-queue"] });
    },
  });
}

// ===== QR Code Queries =====

export function useCampaignQRCode(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-qr", slug],
    enabled: enabled && !!slug,
    queryFn: async () => {
      const response = await api.get<{
        campaign_slug: string;
        qr_code_base64: string;
        qr_code_url: string;
      }>(`/utils/qrcode/campaign/${slug}/base64`);
      return response.data;
    },
  });
}

export function useDonationQRCode(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["donation-qr", slug],
    enabled: enabled && !!slug,
    queryFn: async () => {
      const qrCode = await api.get(`/utils/qrcode/donation/${slug}`, {
        responseType: "blob",
      });
      // Convert blob to data URL
      const reader = new FileReader();
      return new Promise<string>((resolve) => {
        reader.onloadend = () => {
          resolve(reader.result as string);
        };
        reader.readAsDataURL(qrCode.data);
      });
    },
  });
}

export function useShortCodeQRCode(shortCode?: string, enabled = true) {
  return useQuery({
    queryKey: ["shortcode-qr", shortCode],
    enabled: enabled && !!shortCode,
    queryFn: async () => {
      const qrCode = await api.get(`/utils/qrcode/short/${shortCode}`, {
        responseType: "blob",
      });
      // Convert blob to data URL
      const reader = new FileReader();
      return new Promise<string>((resolve) => {
        reader.onloadend = () => {
          resolve(reader.result as string);
        };
        reader.readAsDataURL(qrCode.data);
      });
    },
  });
}

// ===== Recurring Donation Queries & Mutations =====

export function useUserRecurringDonations(enabled = true) {
  return useQuery({
    queryKey: ["user-recurring-donations"],
    enabled,
    queryFn: async () => {
      const response = await api.get<RecurringDonationListResponse>("/payments/donations/recurring");
      return response.data;
    },
  });
}

export function useCreateRecurringDonation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      campaign_id,
      amount,
      frequency,
      anchor_date,
    }: {
      campaign_id: number;
      amount: number;
      frequency: "WEEKLY" | "MONTHLY" | "QUARTERLY" | "ANNUAL";
      anchor_date?: string;
    }) => {
      const response = await api.post<RecurringDonation>("/payments/donations/recurring", {
        campaign_id,
        amount,
        frequency,
        anchor_date,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["user-recurring-donations"] });
    },
  });
}

export function useUpdateRecurringDonation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      recurring_donation_id,
      amount,
      frequency,
      is_active,
    }: {
      recurring_donation_id: number;
      amount?: number;
      frequency?: "WEEKLY" | "MONTHLY" | "QUARTERLY" | "ANNUAL";
      is_active?: boolean;
    }) => {
      const response = await api.patch<RecurringDonation>(
        `/payments/donations/recurring/${recurring_donation_id}`,
        {
          amount,
          frequency,
          is_active,
        }
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["user-recurring-donations"] });
    },
  });
}

export function useCancelRecurringDonation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (recurring_donation_id: number) => {
      await api.delete(`/payments/donations/recurring/${recurring_donation_id}`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["user-recurring-donations"] });
    },
  });
}

// ===== Proof Queries & Mutations =====

export function useCampaignProofs(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-proofs", slug],
    enabled: enabled && !!slug,
    queryFn: async () => {
      const response = await api.get<Proof[]>(`/uploads/proofs/${slug}`);
      return response.data;
    },
  });
}

export function useUploadCampaignProof() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      slug,
      formData,
    }: {
      slug: string;
      formData: FormData;
    }) => {
      const response = await api.post<Proof>(`/uploads/proofs/${slug}`, formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-proofs", slug] });
    },
  });
}

export function useDeleteCampaignProof() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, proofId }: { slug: string; proofId: number }) => {
      await api.delete(`/uploads/proofs/${slug}/${proofId}`);
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-proofs", slug] });
    },
  });
}

// ===== Fees =====

export function useFees() {
  return useQuery({
    queryKey: ["fees"],
    queryFn: async () => {
      const response = await api.get<FeesResponse>("/fees");
      return response.data;
    },
  });
}

export function useFeeChanges() {
  return useQuery({
    queryKey: ["admin-fee-changes"],
    refetchInterval: 60_000, // the worker sends the emails in the background
    queryFn: async () => {
      const response = await api.get<FeeChangeList>("/admin/fee-changes");
      return response.data;
    },
  });
}

function useFeeChangeMutation<T>(send: (input: T) => Promise<unknown>) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: send,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["fees"] });
      queryClient.invalidateQueries({ queryKey: ["admin-fee-changes"] });
    },
  });
}

export function usePreviewFeeChange() {
  return useMutation({
    mutationFn: async (params: { rail: FeeRail; new_percent: number }) => {
      const response = await api.get<FeeComparison>("/admin/fee-changes/preview", { params });
      return response.data;
    },
  });
}

export function useScheduleFeeChange() {
  return useFeeChangeMutation((input: { rail: FeeRail; new_percent: number; starts_on: string }) =>
    api.post("/admin/fee-changes", input));
}

export function useCancelFeeChange() {
  return useFeeChangeMutation((changeId: number) => api.post(`/admin/fee-changes/${changeId}/cancel`));
}

// ===== Commissions & Revenue Management =====

export function useCommissionPayoutAccount(enabled = true) {
  return useQuery({
    queryKey: ["commission-payout-account"],
    enabled,
    queryFn: async () => {
      const response = await api.get<{ wave_number: string; source: string; admin_name: string }>(
        "/admin/commissions/payout-account"
      );
      return response.data;
    },
  });
}

export function useAdminCommissionsSummary(enabled = true) {
  return useQuery({
    queryKey: ["admin-commissions-summary"],
    enabled,
    queryFn: async () => {
      const response = await api.get<CommissionSummary>("/admin/commissions");
      return response.data;
    },
  });
}

export function useAdminCommissionSources(skip: number = 0, limit: number = 100, enabled = true) {
  return useQuery({
    queryKey: ["admin-commission-sources", skip, limit],
    enabled,
    queryFn: async () => {
      const response = await api.get<CommissionSourceItem[]>("/admin/commissions/sources", {
        params: { skip, limit },
      });
      return response.data;
    },
  });
}

export function useWithdrawCommissions() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ amount, reason }: { amount: number; reason?: string }) => {
      const response = await api.post<AdminCommissionWithdrawalResponse>("/admin/commissions/withdraw", {
        amount,
        reason,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-commissions-summary"] });
      queryClient.invalidateQueries({ queryKey: ["admin-payouts-overview"] });
      queryClient.invalidateQueries({ queryKey: ["admin-financial-summary"] });
    },
  });
}

export function useWithdrawCampaignFunds() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ campaignId, amount }: { campaignId: number; amount: number }) => {
      const response = await api.post<CampaignWithdrawalResponse | WithdrawalPendingApprovalResponse>("/payments/withdraw", {
        campaign_id: campaignId,
        amount,
      });
      return { ...response.data, campaignId };
    },
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: ["my-campaigns"] });
      queryClient.invalidateQueries({ queryKey: ["session", "me"] });
      queryClient.invalidateQueries({ queryKey: ["campaign-withdrawal-summary", variables.campaignId] });
      queryClient.invalidateQueries({ queryKey: ["withdrawal-requests", variables.campaignId] });
    },
  });
}

export function useCampaignWithdrawalSummary(campaignId?: number, enabled = true) {
  return useQuery({
    queryKey: ["campaign-withdrawal-summary", campaignId],
    enabled: enabled && Boolean(campaignId),
    queryFn: async () => {
      const response = await api.get<CampaignWithdrawalSummaryResponse>(`/payments/withdraw/summary/${campaignId}`);
      return response.data;
    },
  });
}

// ===== Admin Global Search =====

export function useAdminGlobalSearch(
  q: string | undefined,
  models?: string,
  page = 1,
  pageSize = 20,
  enabled = true,
) {
  return useQuery({
    queryKey: ["admin-global-search", q, models, page, pageSize],
    enabled: enabled && !!q && q.trim().length > 0,
    queryFn: async () => {
      const params: Record<string, unknown> = { page, page_size: pageSize };
      if (q) params.q = q;
      if (models) params.models = models;
      const response = await api.get<AdminSearchResponse>("/search", { params });
      return response.data;
    },
  });
}

// ===== Campaign Updates =====

export function useCampaignUpdates(slug?: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-updates", slug],
    enabled: enabled && Boolean(slug),
    queryFn: async () => {
      const response = await api.get<CampaignUpdate[]>(`/campaigns/${slug}/updates`);
      return response.data;
    },
  });
}

export function usePostCampaignUpdate() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, formData }: { slug: string; formData: FormData }) => {
      const response = await api.post<CampaignUpdate>(`/campaigns/${slug}/updates`, formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return response.data;
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-updates", slug] });
    },
  });
}

export function useDeleteCampaignUpdate() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, updateId }: { slug: string; updateId: number }) => {
      await api.delete(`/campaigns/${slug}/updates/${updateId}`);
    },
    onSuccess: (_, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-updates", slug] });
    },
  });
}

export function useUploadCampaignCover() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, file }: { slug: string; file: File }) => {
      const formData = new FormData();
      formData.append("file", file);
      const response = await api.post<{ cover_image_url: string }>(
        `/campaigns/${slug}/cover`,
        formData,
        { headers: { "Content-Type": "multipart/form-data" } },
      );
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["my-campaigns"] });
    },
  });
}

// ===== Donor features: giving history, campaign subscriptions =====

export type MyDonationItem = {
  id: number;
  client_reference: string;
  amount: number;
  status: string;
  message: string | null;
  created_at: string | null;
  campaign_id: number;
  campaign_title: string;
  campaign_slug: string;
};

export type MySubscriptionItem = {
  campaign_id: number;
  campaign_title: string;
  campaign_slug: string;
  campaign_status: string;
  cover_image_url: string | null;
  subscribed_at: string | null;
};

export function useMyDonations(enabled = true) {
  return useQuery({
    queryKey: ["my-donations-history"],
    enabled,
    queryFn: async () => {
      const response = await api.get<MyDonationItem[]>("/payments/donations/me", { params: { limit: 100 } });
      return response.data;
    },
  });
}

export function useMySubscriptions(enabled = true) {
  return useQuery({
    queryKey: ["my-subscriptions"],
    enabled,
    queryFn: async () => {
      const response = await api.get<MySubscriptionItem[]>("/me/subscriptions");
      return response.data;
    },
  });
}

export function useCampaignSubscription(slug: string, enabled = true) {
  return useQuery({
    queryKey: ["campaign-subscription", slug],
    enabled,
    retry: false,
    queryFn: async () => {
      const response = await api.get<{ subscribed: boolean }>(`/campaigns/${slug}/subscription`);
      return response.data;
    },
  });
}

export function useToggleCampaignSubscription() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, subscribe }: { slug: string; subscribe: boolean }) => {
      const response = subscribe
        ? await api.post<{ subscribed: boolean }>(`/campaigns/${slug}/subscribe`)
        : await api.delete<{ subscribed: boolean }>(`/campaigns/${slug}/subscribe`);
      return response.data;
    },
    onSuccess: (_data, { slug }) => {
      queryClient.invalidateQueries({ queryKey: ["campaign-subscription", slug] });
      queryClient.invalidateQueries({ queryKey: ["my-subscriptions"] });
    },
  });
}

export type PaymentStatus = {
  client_reference: string;
  status: "PENDING" | "SUCCEEDED" | "FAILED" | "REFUNDED";
  amount: number;
  campaign_slug: string | null;
  campaign_title: string | null;
};

/** Asks for a payment's status every few seconds until it is settled, for a
 * minute. `isWaiting` is true during that time. */
export function usePaymentStatus(reference: string | null) {
  const [minuteOver, setMinuteOver] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setMinuteOver(true), 60_000);
    return () => clearTimeout(timer);
  }, []);

  const { data } = useQuery({
    queryKey: ["payment-status", reference],
    enabled: Boolean(reference),
    retry: false,
    refetchInterval: ({ state }) => (minuteOver || (state.data && state.data.status !== "PENDING") ? false : 5000),
    queryFn: async () => (await api.get<PaymentStatus>(`/payments/donations/${reference}/status`)).data,
  });
  const isOpen = !data || data.status === "PENDING";
  return { payment: data, isWaiting: Boolean(reference) && isOpen && !minuteOver };
}
