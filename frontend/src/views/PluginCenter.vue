<template>
  <div class="app-page">
    <PageContainer>
      <template #header>
        <PageHeader :title="t('plugin.title')" :description="t('plugin.description')">  <!-- FIXED: 硬编码中文→t() -->
          <template #actions>
            <!-- 官网账户状态区（双版账户打通）：商城可用时展示 -->
            <template v-if="accountVisible">
              <el-dropdown v-if="officialUser" trigger="click" @command="onOfficialAccountCommand">
                <el-tag type="success" effect="light" size="large" class="official-account-chip">
                  <el-icon><UserFilled /></el-icon>
                  <span>{{ officialUser.username }}</span>
                  <el-icon class="el-icon--right"><ArrowDown /></el-icon>
                </el-tag>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item v-if="officialStatus.marketplace_host" disabled>
                      {{ t('plugin.officialAccountHost', { host: officialStatus.marketplace_host }) }}
                    </el-dropdown-item>
                    <el-dropdown-item command="logout" :divided="!!officialStatus.marketplace_host">
                      {{ t('common.logout') }}
                    </el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
              <el-tooltip v-else :content="t('plugin.officialAccountTip')" placement="bottom">
                <el-button type="primary" plain @click="openAuthDialog({ tab: 'login' })">
                  <el-icon class="mr-1"><User /></el-icon>
                  {{ t('plugin.officialAccountLogin') }}
                </el-button>
              </el-tooltip>
            </template>
          </template>
        </PageHeader>
      </template>

    <el-alert
      type="warning"
      :closable="false"
      show-icon
      class="mb-4"
      :title="t('plugin.trustedCodeWarning')"
    />

    <el-row :gutter="16" class="mb-4">
      <el-col :span="8">
        <el-card shadow="never">
          <el-statistic :title="t('plugin.marketPlugins')" :value="marketplaceList.length" />  <!-- FIXED: 硬编码中文→t() -->
        </el-card>
      </el-col>
      <el-col :span="8">
        <el-card shadow="never">
          <el-statistic :title="t('plugin.installedPlugins')" :value="installedList.length" />  <!-- FIXED: 硬编码中文→t() -->
        </el-card>
      </el-col>
      <el-col :span="8">
        <el-card shadow="never">
          <el-statistic :title="t('plugin.purchasedPaid')" :value="purchasedPaidCount" />  <!-- FIXED: 硬编码中文→t() -->
        </el-card>
      </el-col>
    </el-row>

    <el-row v-if="showSuperuserZipUpload" :gutter="16" class="mb-4">
      <el-col :span="24">
        <TableCard>
          <template #header>
            <div class="font-medium">{{ t('plugin.localUploadTitle') }}</div>
          </template>
          <p class="text-xs mb-3" style="color: var(--el-text-color-secondary)" v-html="sanitizeHtml(t('plugin.localUploadDesc'))"></p>
          <el-input
            v-model="ossPackageSignature"
            type="textarea"
            :rows="2"
            class="mb-2"
            :placeholder="t('plugin.packageSignaturePlaceholder')"
          />
          <div class="text-xs mb-3" style="color: var(--el-text-color-secondary)">
            {{ t('plugin.packageHash') }}: {{ ossPackageSha256 || '—' }}
          </div>
          <el-upload
            ref="ossZipUploadRef"
            :limit="1"
            accept=".zip"
            :http-request="handleOssPluginZipUpload"
          >
            <el-button type="primary" :loading="ossZipUploading" :disabled="ossZipUploading || !ossPackageSignature.trim()">{{ t('plugin.selectZipAndInstall') }}</el-button>
            <template #tip>
              <div class="text-xs mt-2" style="color: var(--el-text-color-secondary)">{{ t('plugin.installSuccessListRefresh') }}</div>
            </template>
          </el-upload>
        </TableCard>
      </el-col>
    </el-row>

    <el-row :gutter="16">
      <el-col :span="12">
        <TableCard>
          <template #header>
            <div class="flex items-center justify-between">
              <div class="font-medium">{{ t('plugin.marketTitle') }}</div>
              <div class="text-xs" style="color: var(--el-text-color-secondary)">{{ t('plugin.marketDesc') }}</div>
            </div>
          </template>
          <TableSkeleton v-if="marketLoading && marketplaceList.length === 0" :rows="5" />
          <el-table
            v-else
            v-loading="marketLoading"
            class="plugin-marketplace-table"
            :data="paginatedMarketplaceList"
            stripe
            :empty-text="marketplaceEmptyText"
          >
            <el-table-column :label="t('plugin.colName')" min-width="160">
              <template #default="{ row }">
                <el-link type="primary" :underline="false" @click="$router.push('/plugins/detail/' + row.id)">{{ row.name }}</el-link>
                <el-tag v-if="row.is_official" size="small" type="primary" class="ml-1">{{ t('plugin.official') }}</el-tag>
                <el-tag v-if="row.status === 'deprecated'" size="small" type="danger" class="ml-1">{{ t('plugin.deprecated') }}</el-tag>
                <el-tag v-else-if="row.min_oss_version" size="small" type="info" class="ml-1">≥ {{ row.min_oss_version }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="version" :label="t('common.version')" width="100" />
            <el-table-column :label="t('common.type')" width="100">
              <template #default="{ row }">
                <el-tag size="small" :type="row.type === 'free' ? 'success' : 'warning'">
                  {{ row.type === 'free' ? t('plugin.free') : t('plugin.paid') }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column :label="t('plugin.price')" min-width="190">
              <template #default="{ row }">
                <span v-if="row.type === 'free' || priceTiersOf(row).length === 0">-</span>
                <el-tooltip
                  v-else-if="priceTiersOf(row).length > 1"
                  placement="top"
                  :content="priceTierSummary(row)"
                >
                  <span class="text-orange-500 font-medium" style="cursor: help">{{ lowestPriceLabel(row) }}</span>
                </el-tooltip>
                <span v-else class="text-orange-500 font-medium">{{ lowestPriceLabel(row) }}</span>
                <div v-if="trialStateOf(row.id) === 'active'" class="mt-1">
                  <el-tag size="small" type="success">{{ t('plugin.trialDaysLeft', { days: trialDaysLeft(row.id) }) }}</el-tag>
                </div>
                <div v-else-if="hasPluginTrial(row)" class="mt-1">
                  <el-tag size="small" type="success">{{ t('plugin.trialDays', { days: row.trial_days }) }}</el-tag>
                </div>
              </template>
            </el-table-column>
            <el-table-column :label="t('common.action')" width="150">
              <template #default="{ row }">
                <!-- FIXED: [2026-10-11] 试用闭环：paid+可试用 且未购 → 「试用 N 天」（开通后自动安装）；
                     试用中 → 剩余天数 + 一键购买转正式；试用已结束 → 标签 + 一键购买；已购/免费 → 安装 -->
                <template v-if="row.type === 'paid' && !isPurchased(row.id)">
                  <div v-if="trialStateOf(row.id) === 'active'" class="flex flex-col items-start gap-1">
                    <el-tag size="small" type="success">{{ t('plugin.trialDaysLeft', { days: trialDaysLeft(row.id) }) }}</el-tag>
                    <el-button type="warning" size="small" @click="onClickBuy(row)">{{ t('plugin.buyNow') }}</el-button>
                  </div>
                  <div v-else class="flex flex-col items-start gap-1">
                    <el-button
                      v-if="hasPluginTrial(row) && trialStateOf(row.id) === 'none'"
                      type="success"
                      size="small"
                      :loading="trialLoadingId === row.id"
                      :disabled="installingId !== ''"
                      @click="onClickTrial(row)"
                    >
                      {{ t('plugin.trialNow', { days: row.trial_days }) }}
                    </el-button>
                    <el-tag v-else-if="hasPluginTrial(row)" size="small" type="info">{{ t('plugin.trialExpiredTag') }}</el-tag>
                    <el-button type="warning" size="small" @click="onClickBuy(row)">{{ t('plugin.buyNow') }}</el-button>
                  </div>
                </template>
                <el-button
                  v-else
                  type="primary"
                  size="small"
                  :loading="installingId === row.id"
                  :disabled="installingId !== ''"
                  @click="onClickInstall(row)"
                >
                  {{ t('plugin.install') }}
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="marketplaceList.length > 0" class="flex justify-end mt-4 pagination-wrapper">
            <el-pagination
              v-model:current-page="marketPage"
              v-model:page-size="marketPageSize"
              :total="marketplaceList.length"
              layout="total, sizes, prev, pager, next, jumper"
              :page-sizes="[10, 20, 50, 100]"
              :prev-text="t('pagination.prev')"
              :next-text="t('pagination.next')"
              size="small"
            />
          </div>
        </TableCard>
      </el-col>
      <el-col :span="12">
        <TableCard>
          <template #header>
            <div class="flex items-center justify-between">
              <div class="font-medium">{{ t('plugin.installedPlugins') }}</div>
              <div class="text-xs" style="color: var(--el-text-color-secondary)">{{ t('plugin.installedDesc') }}</div>
            </div>
          </template>
          <TableSkeleton v-if="installedLoading && installedList.length === 0" :rows="4" />
          <el-table v-else v-loading="installedLoading" :data="paginatedInstalledList" stripe :empty-text="t('plugin.noInstalled')">
            <el-table-column :label="t('plugin.colName')" min-width="140">
              <template #default="{ row }">
                <span>{{ row.name }}</span>
                <el-tag v-if="row.type === 'paid' && !isPurchased(row.id)" size="small" type="danger" class="ml-1">{{ t('plugin.expired') }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="version" :label="t('common.version')" width="120" />
            <el-table-column :label="t('common.type')" width="100">
              <template #default="{ row }">
                <el-tag size="small" :type="row.type === 'free' ? 'success' : 'warning'">
                  {{ row.type === 'free' ? t('plugin.free') : t('plugin.paid') }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column v-if="isServerEdition" :label="t('plugin.healthStatus')" width="100">
              <template #default="{ row }">
                <template v-if="pluginHealthMap[row.id]">
                  <el-tag v-if="pluginHealthMap[row.id].healthy" size="small" type="success">{{ t('common.normal') }}</el-tag>
                  <el-tooltip v-else :content="pluginHealthMap[row.id].last_error ? t('plugin.errorCountWithDetail', { count: pluginHealthMap[row.id].error_count, detail: pluginHealthMap[row.id].last_error }) : t('plugin.errorCount', { count: pluginHealthMap[row.id].error_count })">
                    <el-tag size="small" type="danger">{{ t('plugin.abnormal') }}</el-tag>
                  </el-tooltip>
                </template>
                <span v-else class="text-gray-400 text-xs">-</span>
              </template>
            </el-table-column>
            <el-table-column v-if="isServerEdition" :label="t('plugin.securityScan')" width="100">
              <template #default="{ row }">
                <template v-if="pluginSecurityReports[row.id]">
                  <el-tag size="small" :type="pluginSecurityReports[row.id].risk_level === 'high' ? 'danger' : pluginSecurityReports[row.id].risk_level === 'medium' ? 'warning' : 'success'">
                    {{ pluginSecurityReports[row.id].risk_level === 'high' ? t('plugin.riskHigh') : pluginSecurityReports[row.id].risk_level === 'medium' ? t('plugin.riskMedium') : t('plugin.riskLow') }}
                  </el-tag>
                </template>
                <span v-else class="text-gray-400 text-xs">-</span>
              </template>
            </el-table-column>
            <el-table-column :label="t('common.action')" width="120">
              <template #default="{ row }">
                <el-button type="danger" size="small" :loading="installingId === row.id" :disabled="installingId !== ''" @click="uninstallPlugin(row.id)">
                  {{ t('plugin.uninstall') }}
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="installedList.length > 0" class="flex justify-end mt-4 pagination-wrapper">
            <el-pagination
              v-model:current-page="installedPage"
              v-model:page-size="installedPageSize"
              :total="installedList.length"
              layout="total, sizes, prev, pager, next, jumper"
              :page-sizes="[10, 20, 50, 100]"
              :prev-text="t('pagination.prev')"
              :next-text="t('pagination.next')"
              size="small"
            />
          </div>
        </TableCard>
      </el-col>
    </el-row>

    <el-dialog
      v-model="purchaseDialogVisible"
      :title="t('plugin.purchaseDialogTitle', { name: purchaseTarget?.name || '' })"
      width="480px"
      :close-on-click-modal="false"
      destroy-on-close
    >
      <div v-if="purchaseTarget" class="purchase-dialog-content">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item :label="t('plugin.fieldName')">{{ purchaseTarget.name }}</el-descriptions-item>
          <el-descriptions-item :label="t('common.type')">
            <el-tag size="small" type="warning">{{ t('plugin.paid') }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item :label="t('plugin.price')">
            <span v-if="purchasePriceTiers.length > 0" class="text-orange-500 font-medium">
              {{ purchasePriceTiers.map((tier) => tier.label).join(' / ') }}
            </span>
            <span v-else>-</span>
          </el-descriptions-item>
        </el-descriptions>
        <el-form label-width="80px" class="mt-4">
          <el-form-item v-if="purchasePriceTiers.length > 0" :label="t('plugin.billingPeriod')">
            <!-- 周期选择器：仅列出该插件实际有价格的档位（月/季/年/终身），缺失档不显示 -->
            <el-radio-group v-model="purchaseBillingPeriod">
              <el-radio-button
                v-for="tier in purchasePriceTiers"
                :key="tier.period"
                :value="tier.period"
              >
                {{ tier.label }}
              </el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item v-if="selectedPurchaseTier" :label="t('plugin.amountDue')">
            <span class="text-orange-500 text-lg font-semibold">{{ formatPluginPriceCents(selectedPurchaseTier.cents) }}</span>
            <span class="ml-2 text-xs" style="color: var(--el-text-color-secondary)">{{ selectedPurchaseTier.label }}</span>
          </el-form-item>
        </el-form>
        <el-alert
          v-if="purchaseError"
          :title="purchaseError"
          type="error"
          show-icon
          :closable="false"
          class="mt-3"
        />
      </div>
      <template #footer>
        <el-button @click="purchaseDialogVisible = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="purchaseLoading" @click="doEmbeddedPurchase">
          {{ t('plugin.confirmPurchase') }}
        </el-button>
      </template>
    </el-dialog>

    </PageContainer>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, onActivated, computed, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowDown, User, UserFilled } from '@element-plus/icons-vue'
import type { UploadInstance, UploadRequestOptions } from 'element-plus'
import api from '@/utils/http'
import { logger } from '@/utils/logger'
import { classifyOfficialAccountError } from '@/utils/officialAccount'
import { hasPluginTrial, formatPluginPriceCents, lowestPluginSubscriptionTier, pluginPerpetualTier, resolvePluginPriceTiers } from '../utils/pluginMarketplaceStatus'
import type { PluginPricePeriod } from '../utils/pluginMarketplaceStatus'
import { useOfficialAccount } from '../composables/useOfficialAccount'

import TableSkeleton from '../components/TableSkeleton.vue'
import { getFriendlyError, promptUpgradeHookReportIfPresent } from '../utils/errorMessage'
import PageContainer from '../components/PageContainer.vue'
import PageHeader from '../components/PageHeader.vue'
import TableCard from '../components/TableCard.vue'
import { getVerifiedRoleInfo } from '../utils/auth' // FIX C-3: 改用后端验证角色
import { sanitizeHtml } from '@/utils/sanitize'

// FIX: [2026-07-04] useI18n 已导入但未解构 t，模板/脚本中 t 为 undefined 导致 ReferenceError [全栈工程师]
const { t } = useI18n()
const router = useRouter()

// 官网账户（双版账户打通）：登录态/弹窗/门控由共享 composable 管理
const {
  officialUser,
  officialStatus,
  accountVisible,
  isMarketplacePlugin,
  refreshOfficialAccount,
  openAuthDialog,
  ensureOfficialAccount,
  logoutOfficialAccount,
  guideOfficialAccountOnError,
} = useOfficialAccount()

type PluginRow = {
  id: string
  name: string
  version: string
  type: string
  package_url?: string
  status?: string
  deprecated_message?: string
  min_oss_version?: string
  is_official?: boolean
  price_monthly?: number
  price_quarterly?: number
  price_yearly?: number
  price_perpetual?: number
  trial_days?: number
}

// 插件市场
const marketplaceList = ref<PluginRow[]>([])
const marketPage = ref(1)
const marketPageSize = ref(10)
const paginatedMarketplaceList = computed(() => {
  const start = (marketPage.value - 1) * marketPageSize.value
  const end = start + marketPageSize.value
  return marketplaceList.value.slice(start, end)
})
watch(marketplaceList, () => { marketPage.value = 1 })

// 已安装插件
const installedList = ref<PluginRow[]>([])
const installedPage = ref(1)
const installedPageSize = ref(10)
const paginatedInstalledList = computed(() => {
  const start = (installedPage.value - 1) * installedPageSize.value
  const end = start + installedPageSize.value
  return installedList.value.slice(start, end)
})
watch(installedList, () => { installedPage.value = 1 })

const purchasedIds = ref<string[]>([])
const marketLoading = ref(false)
const installedLoading = ref(false)
const marketplaceEmptyText = ref(t('plugin.marketEmpty'))
const installingId = ref('')
const showSuperuserZipUpload = ref(false)

// 插件健康监控
const pluginHealthMap = ref<Record<string, { healthy: boolean; error_count: number; last_error: string }>>({})

// 插件安全扫描报告
const pluginSecurityReports = ref<Record<string, Record<string, unknown>>>({})

const isServerEdition = (import.meta.env.VITE_APP_EDITION || 'oss') === 'server'

const loadPluginHealth = async () => {
  if (!isServerEdition) return
  try {
    const res = await api.get('/api/v1/plugins/runtime/health-status')
    if (res.data?.items && Array.isArray(res.data.items)) {
      for (const item of res.data.items) {
        pluginHealthMap.value[item.plugin_id] = {
          healthy: item.healthy,
          error_count: item.error_count || 0,
          last_error: item.last_error || '',
        }
      }
    }
  } catch { pluginHealthMap.value = {}; logger.warn('加载插件健康数据失败') }
}

const loadSecurityReports = async () => {
  if (!isServerEdition) return
  try {
    const res = await api.get('/api/v1/plugins/runtime/security-report')
    if (res.data?.items && Array.isArray(res.data.items)) {
      for (const item of res.data.items) {
        pluginSecurityReports.value[item.plugin_id] = item
      }
    }
  } catch { pluginSecurityReports.value = {}; logger.warn('加载插件安全报告失败') }
}
const ossZipUploadRef = ref<UploadInstance>()
const ossZipUploading = ref(false)
const ossPackageSignature = ref('')
const ossPackageSha256 = ref('')
const shopUrl = ref('')

const isPurchased = (pluginId: string) => purchasedIds.value.includes(pluginId)
const purchasedPaidCount = computed(() => purchasedIds.value.length)

const purchaseDialogVisible = ref(false)
const purchaseTarget = ref<PluginRow | null>(null)
// 计费周期与后端口径一致：month/quarter/year/perpetual（仅可选中该插件实际有价格的档位）
const purchaseBillingPeriod = ref<PluginPricePeriod>('month')
const purchaseLoading = ref(false)
let paymentPollingTimer: ReturnType<typeof setInterval> | null = null
const purchaseError = ref('')

// ── 价格/试用展示（分 → ¥ 文案；四档：月/季/年/终身） ────────────────────
const priceTiersOf = (row: PluginRow) => resolvePluginPriceTiers(row)
const priceTierSummary = (row: PluginRow) => priceTiersOf(row).map((tier) => tier.label).join(' / ')
// 列表价格列：最低订阅档 + 终身价（如「¥49/月 起 · 终身 ¥1,299」）
const lowestPriceLabel = (row: PluginRow) => {
  const sub = lowestPluginSubscriptionTier(row)
  if (!sub) return ''
  const base = t('plugin.priceFromPrefix') + sub.label + t('plugin.priceFromSuffix')
  const perpetual = pluginPerpetualTier(row)
  return perpetual ? `${base} · ${t('plugin.lifetimeLabel')} ${formatPluginPriceCents(perpetual.cents)}` : base
}
const purchasePriceTiers = computed(() => (purchaseTarget.value ? resolvePluginPriceTiers(purchaseTarget.value) : []))
const selectedPurchaseTier = computed(
  () => purchasePriceTiers.value.find((tier) => tier.period === purchaseBillingPeriod.value) || null
)

// ── 官网账户门控：商城插件（有 package_url 或 type=paid）需登录官网账户 ────
const onClickInstall = (row: PluginRow) => {
  void ensureOfficialAccount(isMarketplacePlugin(row) ? row : null, async () => installPlugin(row))
}

const onClickBuy = (row: PluginRow) => {
  void ensureOfficialAccount(isMarketplacePlugin(row) ? row : null, async () => openEmbeddedPurchase(row))
}

// ── 试用闭环（2026-10-11）：申请 → install-check 放行安装 → 到期购买转正式 ──
type PluginTrialState = { active: boolean; daysLeft: number; expired: boolean }
const trialsMap = ref<Record<string, PluginTrialState>>({})
const trialLoadingId = ref('')

const loadMyTrials = async () => {
  if (!officialUser.value) {
    trialsMap.value = {}
    return
  }
  try {
    const res = await api.get('/api/v1/plugins/marketplace/trial/my', { skipFriendlyMessage: true } as never)
    const items = Array.isArray(res.data?.items) ? res.data.items : []
    const map: Record<string, PluginTrialState> = {}
    const now = Date.now()
    for (const item of items) {
      const pid = String(item?.plugin_id || '')
      if (!pid) continue
      const exp = item?.expires_at ? new Date(item.expires_at).getTime() : 0
      const active = !!item?.is_active && exp > now
      map[pid] = {
        active,
        daysLeft: exp ? Math.max(0, Math.ceil((exp - now) / 86400000)) : 0,
        expired: !active && exp > 0,
      }
    }
    trialsMap.value = map
  } catch {
    trialsMap.value = {}
  }
}

const trialStateOf = (pluginId: string): 'none' | 'active' | 'expired' => {
  const st = trialsMap.value[pluginId]
  if (!st) return 'none'
  return st.active ? 'active' : 'expired'
}

const trialDaysLeft = (pluginId: string) => trialsMap.value[pluginId]?.daysLeft || 0

const onClickTrial = (row: PluginRow) => {
  void ensureOfficialAccount(isMarketplacePlugin(row) ? row : null, async () => {
    trialLoadingId.value = row.id
    try {
      await api.post(`/api/v1/plugins/marketplace/trial/${row.id}/apply`, {}, { skipFriendlyMessage: true })
      ElMessage.success(t('plugin.trialAppliedInstalling'))
      await loadMyTrials()
      await installPlugin(row)
    } catch (error: unknown) {
      // 已申请过（409）：直接刷新状态并安装
      const status = (error as { response?: { status?: number } })?.response?.status
      if (status === 409) {
        await loadMyTrials()
        await installPlugin(row)
        return
      }
      if (classifyOfficialAccountError(error) === 'login') {
        guideOfficialAccountOnError(error, () => onClickTrial(row))
        return
      }
      const friendly = getFriendlyError(error)
      ElMessage.error(friendly.suggestion ? t('common.errorWithSuggestion', { message: friendly.message, suggestion: friendly.suggestion }) : friendly.message)
    } finally {
      trialLoadingId.value = ''
    }
  })
}

const onOfficialAccountCommand = (command: string | number | object) => {
  if (command === 'logout') logoutOfficialAccount()
}

const openEmbeddedPurchase = (row: PluginRow) => {
  purchaseTarget.value = row
  // 默认选中最低订阅档（通常为月付）；该插件没有订阅档时回退到 month
  purchaseBillingPeriod.value = lowestPluginSubscriptionTier(row)?.period || 'month'
  purchaseError.value = ''
  purchaseDialogVisible.value = true
}

const doEmbeddedPurchase = async () => {
  if (!purchaseTarget.value) return
  purchaseLoading.value = true
  purchaseError.value = ''
  try {
    const res = await api.post('/api/v1/plugins/marketplace/purchase', {
      plugin_id: purchaseTarget.value.id,
      billing_period: purchaseBillingPeriod.value,
    }, { skipFriendlyMessage: true })
    const orderData = res.data
    if (orderData.status === 'paid' || orderData.status === 'active') {
      purchaseDialogVisible.value = false
      ElMessage.success(t('plugin.buySuccessInstalling'))
      await installPlugin(purchaseTarget.value)
    } else if (orderData.payment_url) {
      purchaseDialogVisible.value = false
      ElMessage.info(t('plugin.payPageHint'))
      const payWindow = window.open(orderData.payment_url, '_blank', 'width=600,height=700')
      if (paymentPollingTimer) clearInterval(paymentPollingTimer)
      let paymentPollRetries = 0
      paymentPollingTimer = setInterval(async () => {
        if (payWindow?.closed) {
          clearInterval(paymentPollingTimer!)
          paymentPollingTimer = null
          return
        }
        try {
          const checkRes = await api.post('/api/v1/plugins/marketplace/purchase/confirm', {
            order_id: orderData.order_id,
          }, { skipFriendlyMessage: true })
          if (checkRes.data.status === 'paid' || checkRes.data.status === 'active') {
            clearInterval(paymentPollingTimer!)
            paymentPollingTimer = null
            payWindow?.close()
            ElMessage.success(t('plugin.paySuccessInstalling'))
            if (purchaseTarget.value) {
              await installPlugin(purchaseTarget.value)
            }
          }
        } catch {
          paymentPollRetries++
          if (paymentPollRetries >= 20) {
            clearInterval(paymentPollingTimer!)
            paymentPollingTimer = null
            ElMessage.warning(t('plugin.payTimeout'))
          }
        }
      }, 3000)
    } else {
      purchaseDialogVisible.value = false
      ElMessage.success(t('plugin.orderCreated'))
      await loadData()
    }
  } catch (error: unknown) {
    // 官网账户 token 缺失/失效：关闭购买弹窗，先登录官网账户，成功后自动重新打开购买
    if (classifyOfficialAccountError(error) === 'login') {
      purchaseDialogVisible.value = false
      const target = purchaseTarget.value
      guideOfficialAccountOnError(error, async () => {
        if (target) openEmbeddedPurchase(target)
      })
      return
    }
    const friendly = getFriendlyError(error)
    purchaseError.value = friendly.suggestion ? t('common.errorWithSuggestion', { message: friendly.message, suggestion: friendly.suggestion }) : friendly.message
  } finally {
    purchaseLoading.value = false
  }
}

const emitPluginUpdated = () => {
  window.dispatchEvent(new Event('plugins-updated'))
}

// FIX C-3: 改用后端验证的权威角色信息
const refreshSuperuserZipVisibility = async () => {
  const info = await getVerifiedRoleInfo()
  showSuperuserZipUpload.value = !!info?.isSuperuser
}

type UploadErrorCallbackArg = Parameters<NonNullable<UploadRequestOptions['onError']>>[0]

const handleOssPluginZipUpload = async (options: UploadRequestOptions) => {
  ossZipUploading.value = true
  const signature = ossPackageSignature.value.trim()
  if (!signature) {
    const line = t('plugin.packageSignatureRequired')
    ElMessage.warning(line)
    options.onError?.(new Error(line) as UploadErrorCallbackArg)
    ossZipUploading.value = false
    return
  }
  const form = new FormData()
  form.append('file', options.file)
  try {
    const digest = await crypto.subtle.digest('SHA-256', await options.file.arrayBuffer())
    const packageSha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
    ossPackageSha256.value = packageSha256
    form.append('package_sha256', packageSha256)
    form.append('package_signature', signature)
    const res = await api.post('/api/v1/plugins/upload', form, { skipFriendlyMessage: true })
    const data = res.data as { plugin_id?: string; operation?: string; version?: string }
    const pid = String(data.plugin_id || '').trim()
    const op = String(data.operation || 'install')
    if (op === 'upgrade') {
      ElMessage.success(t('plugin.upgradeSuccess', { pid, version: data.version || '' }))
    } else {
      ElMessage.success(pid ? t('plugin.installSuccessWithName', { pid }) : t('plugin.installSuccess'))
    }
    emitPluginUpdated()
    await loadData()
    options.onSuccess(data as Record<string, unknown>)
    ossZipUploadRef.value?.clearFiles()
    ossPackageSignature.value = ''
    ossPackageSha256.value = ''
  } catch (error: unknown) {
    const friendly = getFriendlyError(error)
    const line = friendly.suggestion ? t('common.errorWithSuggestion', { message: friendly.message, suggestion: friendly.suggestion }) : friendly.message
    ElMessage.error(line)
    await promptUpgradeHookReportIfPresent(friendly)
    options.onError?.(new Error(line) as UploadErrorCallbackArg)
  } finally {
    ossZipUploading.value = false
  }
}

const loadData = async () => {
  marketLoading.value = true
  installedLoading.value = true
  marketplaceEmptyText.value = t('common.loading')
  try {
    let marketData: PluginRow[] = []
    try {
      const res = await api.get('/api/v1/plugins/marketplace')
      marketData = Array.isArray(res.data) ? res.data : []
    } catch {
      marketplaceEmptyText.value = t('plugin.marketLoadFailed')
    }
    marketplaceList.value = marketData
    if (marketData.length === 0 && marketplaceEmptyText.value === t('common.loading')) {
      marketplaceEmptyText.value = t('plugin.noAvailablePlugins')
    }

    const [installedRes, shopRes, purchasedRes] = await Promise.all([
      api.get('/api/v1/plugins/installed'),
      api.get('/api/v1/plugins/marketplace-shop-url').catch(() => ({ data: { url: '' } })),
      api.get('/api/v1/plugins/purchased').catch(() => ({ data: { plugin_ids: [] } }))
    ])
    installedList.value = Array.isArray(installedRes.data) ? installedRes.data : []
    shopUrl.value = (shopRes?.data?.url || '').trim() || ''
    purchasedIds.value = Array.isArray(purchasedRes?.data?.plugin_ids) ? purchasedRes.data.plugin_ids : []
    // FIXED: [2026-10-11] 试用状态随列表刷新（官网账户登录时）
    await loadMyTrials()
  } finally {
    marketLoading.value = false
    installedLoading.value = false
  }
}

const onPurchaseSync = () => {
  void loadData()
}

// 官网账户登录/登出后刷新商城与已购数据
const onOfficialAccountChanged = () => {
  void loadData()
}

const installPlugin = async (row: PluginRow) => {
  installingId.value = row.id
  try {
    const res = await api.post(
      '/api/v1/plugins/marketplace/install',
      {
        plugin_id: row.id,
        package_url: row.package_url || null
      },
      { skipFriendlyMessage: true }
    )
    const data = res.data as { operation?: string; version?: string }
    const op = String(data?.operation || '')
    await loadData()
    emitPluginUpdated()
    if (op === 'upgrade') {
      ElMessage.success(data?.version ? t('plugin.updatedToVersion', { version: data.version }) : t('plugin.updatedLatest'))
    } else {
      ElMessage.success(t('plugin.installAndOpen'))
      await router.push(`/plugins/runtime/${row.id}`)
    }
  } catch (error: unknown) {
    // 官网账户 token 缺失/失效：弹官网登录弹窗，登录成功后自动继续安装
    if (guideOfficialAccountOnError(error, () => installPlugin(row))) return
    const friendly = getFriendlyError(error)
    ElMessage.error(friendly.suggestion ? t('common.errorWithSuggestion', { message: friendly.message, suggestion: friendly.suggestion }) : friendly.message)
    await promptUpgradeHookReportIfPresent(friendly)
  } finally {
    installingId.value = ''
  }
}

const uninstallPlugin = async (pluginId: string) => {
  let tableHint = ''
  // FIXED: [2026-10-11] 后端卸载要求 confirm=true + confirm_phrase（ack_phrase，形如 "UNINSTALL <id>"）：
  // 预览接口一并取回并在 DELETE 时携带；预览失败时从 400 错误文案兜底提取短语重试一次。
  let ackPhrase = ''
  try {
    const prev = await api.get(`/api/v1/plugins/${pluginId}/uninstall-preview`)
    const tables: string[] = Array.isArray(prev.data?.tables) ? prev.data.tables : []
    if (tables.length > 0) {
      tableHint = '\n\n' + t('plugin.uninstallTableHint', { tables: tables.join('、') })
    }
    ackPhrase = String(prev.data?.ack_phrase || '').trim()
  } catch {
    logger.warn('卸载预览失败，继续卸载流程')
  }
  try {
    await ElMessageBox.confirm(
      t('plugin.uninstallConfirmMessage', { tableHint }),
      t('plugin.uninstallConfirmTitle'),
      { type: 'warning', confirmButtonText: t('plugin.uninstall'), cancelButtonText: t('common.cancel') }
    )
  } catch {
    return
  }
  installingId.value = pluginId
  const doDelete = (phrase?: string) =>
    api.delete(`/api/v1/plugins/${pluginId}`, { params: phrase ? { confirm: true, confirm_phrase: phrase } : { confirm: true } })
  const finishSuccess = async () => {
    await loadData()
    emitPluginUpdated()
    ElMessage.success(t('plugin.uninstallSuccess'))
  }
  try {
    await doDelete(ackPhrase || undefined)
    await finishSuccess()
  } catch (error: unknown) {
    const detail = String((error as { response?: { data?: { detail?: string } } })?.response?.data?.detail || '')
    const m = /confirmation phrase:\s*([^)]+)/.exec(detail)
    if (!ackPhrase && m && m[1]) {
      try {
        await doDelete(m[1].trim())
        await finishSuccess()
      } catch (retryError: unknown) {
        const friendly = getFriendlyError(retryError)
        ElMessage.error(friendly.suggestion ? t('common.errorWithSuggestion', { message: friendly.message, suggestion: friendly.suggestion }) : friendly.message)
      }
    } else {
      const friendly = getFriendlyError(error)
      ElMessage.error(friendly.suggestion ? t('common.errorWithSuggestion', { message: friendly.message, suggestion: friendly.suggestion }) : friendly.message)
    }
  } finally {
    installingId.value = ''
  }
}

onMounted(async () => {
  try {
    refreshSuperuserZipVisibility()
    void refreshOfficialAccount()
    await loadData()
    loadPluginHealth()
    loadSecurityReports()
    window.addEventListener('plugin-purchases-updated', onPurchaseSync)
    window.addEventListener('official-account-changed', onOfficialAccountChanged)
  } catch {
    ElMessage.error(t('plugin.loadDataFailed'))
  }
})

onActivated(() => {
  refreshSuperuserZipVisibility()
})

onUnmounted(() => {
  window.removeEventListener('plugin-purchases-updated', onPurchaseSync)
  window.removeEventListener('official-account-changed', onOfficialAccountChanged)
  if (paymentPollingTimer) {
    clearInterval(paymentPollingTimer)
    paymentPollingTimer = null
  }
})
</script>

<style scoped>
.official-account-chip {
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 8px 12px;
}
</style>