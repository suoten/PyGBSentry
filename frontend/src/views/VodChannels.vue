<template>
  <PageContainer>
    <PageHeader :title="t('vodPage.title')" :description="t('vodPage.desc')" />
    <el-card>
      <template #header>
        <div class="flex justify-between items-center">
          <span class="font-semibold">{{ t('vodPage.listTitle') }}</span>
          <el-upload
            :show-file-list="false"
            accept=".mp4"
            :auto-upload="false"
            :on-change="handleFileChange"
          >
            <el-button type="primary" :loading="uploading" :title="t('vodPage.uploadTitle')">{{ t('vodPage.upload') }}</el-button>
          </el-upload>
        </div>
      </template>
      <el-alert type="info" :closable="false" class="mb-4" show-icon :title="t('vodPage.hint')" />
      <el-table v-loading="loading" :data="rows" stripe :empty-text="t('vodPage.empty')">
        <el-table-column prop="name" :label="t('vodPage.nameLabel')" min-width="180" show-overflow-tooltip />
        <el-table-column prop="file_size_text" :label="t('vodPage.sizeLabel')" width="110" />
        <el-table-column prop="created_by" :label="t('vodPage.createdByLabel')" width="130" show-overflow-tooltip />
        <el-table-column :label="t('common.action')" width="180" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" size="small" link @click="playRow(row)">{{ t('vodPage.play') }}</el-button>
            <el-popconfirm :title="t('vodPage.deleteConfirm', { name: row.name })" @confirm="deleteRow(row)">
              <template #reference>
                <el-button type="danger" size="small" link>{{ t('common.delete') }}</el-button>
              </template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card v-if="canReview" class="mt-4">
      <template #header>
        <div class="flex items-center justify-between gap-3">
          <span class="font-semibold">{{ t('vodPage.reconciliationTitle') }}</span>
          <el-button size="small" :loading="reviewLoading" @click="refreshReviewData">{{ t('vodPage.refreshReview') }}</el-button>
        </div>
      </template>
      <el-alert type="warning" :closable="false" show-icon class="mb-4" :title="t('vodPage.reviewSafetyNotice')" />
      <div class="mb-3 text-sm text-gray-500">
        {{ t('vodPage.reconciliationState', { scan: report?.scan_status || '-', playback: report?.playback_state || '-' }) }}
      </div>
      <el-table v-loading="reviewLoading" :data="orphanCandidates" stripe :empty-text="t('vodPage.noCandidates')">
        <el-table-column prop="tenant_id" :label="t('vodPage.tenantLabel')" width="130" show-overflow-tooltip />
        <el-table-column prop="file_name" :label="t('vodPage.fileLabel')" min-width="190" show-overflow-tooltip />
        <el-table-column prop="file_size" :label="t('vodPage.fileSizeLabel')" width="110" />
        <el-table-column prop="status" :label="t('common.status')" width="150" />
        <el-table-column :label="t('common.action')" width="120" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" link :disabled="!row.candidate_key" @click="openReview(row)">
              {{ t('vodPage.recordReview') }}
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="mt-5 mb-2 font-semibold">{{ t('vodPage.reviewHistoryTitle') }}</div>
      <el-table v-loading="reviewLoading" :data="reviewRows" stripe :empty-text="t('vodPage.noReviews')">
        <el-table-column prop="file_name" :label="t('vodPage.fileLabel')" min-width="170" show-overflow-tooltip />
        <el-table-column :label="t('vodPage.decisionLabel')" width="160">
          <template #default="{ row }">{{ decisionLabel(row.decision) }}</template>
        </el-table-column>
        <el-table-column prop="reason" :label="t('vodPage.reasonLabel')" min-width="200" show-overflow-tooltip />
        <el-table-column prop="reviewer_username" :label="t('vodPage.reviewerLabel')" width="130" />
        <el-table-column prop="created_at" :label="t('common.createTime')" min-width="180" />
      </el-table>
    </el-card>

    <el-dialog v-model="reviewDialogVisible" :title="t('vodPage.recordReview')" width="min(560px, 92vw)" destroy-on-close>
      <div v-if="selectedCandidate" class="mb-4 text-sm">
        <div><strong>{{ t('vodPage.fileLabel') }}:</strong> {{ selectedCandidate.file_name }}</div>
        <div><strong>{{ t('vodPage.tenantLabel') }}:</strong> {{ selectedCandidate.tenant_id }}</div>
      </div>
      <el-form label-position="top">
        <el-form-item :label="t('vodPage.decisionLabel')" required>
          <el-select v-model="reviewDecision" class="w-full">
            <el-option value="confirmed_orphan" :label="t('vodPage.decisionConfirmed')" />
            <el-option value="not_orphan" :label="t('vodPage.decisionNotOrphan')" />
            <el-option value="needs_investigation" :label="t('vodPage.decisionInvestigate')" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('vodPage.reasonLabel')" required>
          <el-input v-model="reviewReason" type="textarea" :rows="4" maxlength="2000" show-word-limit />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="reviewDialogVisible = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="submittingReview" :disabled="reviewReason.trim().length < 8" @click="submitReview">
          {{ t('vodPage.submitReview') }}
        </el-button>
      </template>
    </el-dialog>

    <AdvancedVideoPlayerDialog
      v-model="playerVisible"
      :title="playingName"
      :urls="playingUrls"
      :request="playingRequest"
    />
  </PageContainer>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import api from '@/utils/http'
import PageContainer from '../components/PageContainer.vue'
import PageHeader from '../components/PageHeader.vue'
import AdvancedVideoPlayerDialog from '../components/AdvancedVideoPlayerDialog.vue'
import { getFriendlyError } from '../utils/errorMessage'
import { getVerifiedRoleInfo, hasPermission, type RoleInfo } from '../utils/auth'

type VodRow = { id: string; name: string; original_name?: string; file_size_text: string; created_by?: string }
type ReconciliationCandidate = {
  candidate_key?: string
  tenant_id: string
  file_name: string
  file_size?: number
  status: string
}
type ReviewRow = {
  id: number
  file_name: string
  decision: string
  reason: string
  reviewer_username: string
  created_at: string | null
  deletion_authorized: false
}
type ReconciliationReport = {
  scan_status?: string
  playback_state?: string
  items?: ReconciliationCandidate[]
}

const { t } = useI18n()
const rows = ref<VodRow[]>([])
const loading = ref(false)
const uploading = ref(false)
const playerVisible = ref(false)
const playingName = ref('')
const playingUrls = ref<Record<string, string>>({})
const playingRequest = ref<{ status: 'ready'; message?: string }>({ status: 'ready' })
const roleInfo = ref<RoleInfo | null>(null)
const canReview = computed(() => !!roleInfo.value && (
  roleInfo.value.isSuperuser || hasPermission(roleInfo.value.permissions, 'devices.manage')
))
const reviewLoading = ref(false)
const report = ref<ReconciliationReport | null>(null)
const reviewRows = ref<ReviewRow[]>([])
const reviewDialogVisible = ref(false)
const selectedCandidate = ref<ReconciliationCandidate | null>(null)
const reviewDecision = ref<'confirmed_orphan' | 'not_orphan' | 'needs_investigation'>('needs_investigation')
const reviewReason = ref('')
const submittingReview = ref(false)
const orphanCandidates = computed(() =>
  (report.value?.items || []).filter((item) => item.status === 'orphan_candidate')
)

const loadList = async () => {
  loading.value = true
  try {
    const res = await api.get('/api/v1/vod/mp4-channels')
    rows.value = Array.isArray(res.data) ? res.data : []
  } catch (e: unknown) {
    const friendly = getFriendlyError(e)
    ElMessage.error(friendly.message)
  } finally {
    loading.value = false
  }
}

const refreshReviewData = async () => {
  if (!canReview.value) return
  reviewLoading.value = true
  try {
    const [reportResponse, historyResponse] = await Promise.all([
      api.get('/api/v1/vod/mp4-channels/reconciliation'),
      api.get('/api/v1/vod/mp4-reconciliation/reviews', { params: { page: 1, page_size: 100 } }),
    ])
    report.value = reportResponse.data || null
    reviewRows.value = Array.isArray(historyResponse.data?.items) ? historyResponse.data.items : []
  } catch (e: unknown) {
    ElMessage.error(getFriendlyError(e).message)
  } finally {
    reviewLoading.value = false
  }
}

const openReview = (candidate: ReconciliationCandidate) => {
  selectedCandidate.value = candidate
  reviewDecision.value = 'needs_investigation'
  reviewReason.value = ''
  reviewDialogVisible.value = true
}

const decisionLabel = (decision: string) => {
  const labels: Record<string, string> = {
    confirmed_orphan: t('vodPage.decisionConfirmed'),
    not_orphan: t('vodPage.decisionNotOrphan'),
    needs_investigation: t('vodPage.decisionInvestigate'),
  }
  return labels[decision] || decision
}

const submitReview = async () => {
  const candidate = selectedCandidate.value
  const reason = reviewReason.value.trim()
  if (!candidate?.candidate_key || reason.length < 8 || submittingReview.value) return
  submittingReview.value = true
  try {
    await api.post('/api/v1/vod/mp4-reconciliation/reviews', {
      candidate_key: candidate.candidate_key,
      decision: reviewDecision.value,
      reason,
    })
    ElMessage.success(t('vodPage.reviewSaved'))
    reviewDialogVisible.value = false
    await refreshReviewData()
  } catch (e: unknown) {
    ElMessage.error(getFriendlyError(e).message)
  } finally {
    submittingReview.value = false
  }
}

const handleFileChange = async (file: { raw?: File }) => {
  const raw = file?.raw
  if (!raw) return
  if (!raw.name.toLowerCase().endsWith('.mp4')) {
    ElMessage.error(t('vodPage.mp4Only'))
    return
  }
  uploading.value = true
  try {
    const form = new FormData()
    form.append('file', raw)
    await api.post('/api/v1/vod/mp4-channels', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 300000,
    })
    ElMessage.success(t('vodPage.uploaded'))
    await loadList()
    if (canReview.value) await refreshReviewData()
  } catch (e: unknown) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    ElMessage.error(detail || t('vodPage.uploadFailed'))
  } finally {
    uploading.value = false
  }
}

const playRow = async (row: { id: string; name: string }) => {
  try {
    const res = await api.post(`/api/v1/vod/mp4-channels/${row.id}/play`)
    const urls = (res.data?.urls || {}) as Record<string, string>
    if (!Object.values(urls).some(Boolean)) {
      ElMessage.error(t('vodPage.noUrls'))
      return
    }
    playingName.value = row.name
    playingUrls.value = urls
    playingRequest.value = { status: 'ready' }
    playerVisible.value = true
  } catch (e: unknown) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    ElMessage.error(detail || t('vodPage.playFailed'))
  }
}

const deleteRow = async (row: { id: string; name: string }) => {
  try {
    await api.delete(`/api/v1/vod/mp4-channels/${row.id}`)
    ElMessage.success(t('vodPage.deleted'))
    await loadList()
    if (canReview.value) await refreshReviewData()
  } catch (e: unknown) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    ElMessage.error(detail || t('vodPage.deleteFailed'))
  }
}

onMounted(async () => {
  await loadList()
  roleInfo.value = await getVerifiedRoleInfo()
  if (canReview.value) await refreshReviewData()
})
</script>
