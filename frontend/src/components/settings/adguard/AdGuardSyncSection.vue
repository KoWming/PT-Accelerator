<template>
  <form @submit.prevent="saveSettings">
    <div class="settings-inline-note" role="alert">
      <i class="bx bx-info-circle"></i>
      <div>
        <span class="settings-inline-note-title">AdGuard Home 通过 DNS 重写（Rewrite）记录生效。</span>
        <div class="settings-inline-note-text">
          同步时仅管理本程序写入的记录（本地维护同步清单），不会删除你手工添加的重写规则。
          适用于 AdGuard Home 接管内网 DNS、路由器侧 DNS 写入失效的场景。
        </div>
      </div>
    </div>

    <div
      v-if="feedback"
      class="alert mb-3"
      :class="feedback.type === 'success' ? 'alert-success' : 'alert-danger'"
      role="alert"
    >
      {{ feedback.text }}
    </div>

    <section class="settings-form-block">
      <div class="settings-auth-toggle-card settings-backup-toggle-card mb-3">
        <div class="settings-auth-toggle-copy">
          <span class="settings-field-label">同步开关</span>
          <div class="ikuai-toggle-title-row">
            <strong>启用 AdGuard Home 同步</strong>
            <label class="switch settings-auth-switch ikuai-toggle-switch-mobile" for="adguard-enable-mobile">
              <input type="checkbox" id="adguard-enable-mobile" v-model="form.enabled">
              <div class="slider"><div class="circle"></div></div>
            </label>
          </div>
          <p>优选完成后，将 PT / Tracker 相关域名解析写入 AdGuard Home DNS 重写列表。</p>
        </div>
        <label class="switch settings-auth-switch ikuai-toggle-switch-desktop" for="adguard-enable">
          <input type="checkbox" id="adguard-enable" v-model="form.enabled">
          <div class="slider"><div class="circle"></div></div>
        </label>
      </div>

      <div class="settings-field-grid ikuai-settings-field-grid">
        <div class="settings-field-card settings-field-card-full">
          <label class="form-label settings-form-label">AdGuard Home 地址</label>
          <input
            type="text"
            class="form-control settings-standalone-input"
            v-model.trim="form.host"
            placeholder="http://192.168.10.108:3003"
          >
          <p class="text-muted mb-0">需包含端口，例如 http://192.168.10.108:3003；HTTPS 自签证书可关闭下方证书校验。</p>
        </div>
        <div class="settings-field-card ikuai-credential-field">
          <label class="form-label settings-form-label">用户名</label>
          <input
            type="text"
            class="form-control settings-standalone-input"
            v-model.trim="form.username"
            placeholder="admin"
            autocomplete="username"
          >
        </div>
        <div class="settings-field-card ikuai-credential-field">
          <label class="form-label settings-form-label">密码</label>
          <input
            type="password"
            class="form-control settings-standalone-input"
            v-model="form.password"
            placeholder="请输入 AdGuard Home 密码"
            autocomplete="new-password"
          >
        </div>
        <div class="settings-field-card settings-field-card-full">
          <label class="mt-2">
            <input type="checkbox" v-model="form.verify_tls"> 验证 HTTPS 证书
          </label>
          <p class="text-muted mb-0">使用自签证书时可关闭验证。</p>
        </div>
      </div>
    </section>

    <div class="settings-inline-actions settings-cfst-bottom-actions mt-2 ikuai-inline-actions">
      <button
        type="button"
        class="settings-action-btn settings-action-neutral settings-refresh-like-test-btn justify-content-center"
        :disabled="testing || !form.host || !form.username || !form.password"
        @click="testConnection"
      >
        <span v-if="testing" class="spinner-border spinner-border-sm me-2"></span>
        <i v-else class="bx bx-plug me-2"></i>测试连接
      </button>

      <button
        type="button"
        class="settings-action-btn settings-action-neutral settings-refresh-like-test-btn justify-content-center"
        :disabled="syncing || !form.enabled"
        @click="syncNow"
      >
        <span v-if="syncing" class="spinner-border spinner-border-sm me-2"></span>
        <i v-else class="bx bx-refresh me-2"></i>立即同步
      </button>

      <button type="submit" class="settings-save-btn" :disabled="saving">
        <span>
          <span v-if="saving" class="spinner-border spinner-border-sm me-2"></span>
          <i v-else class="bx bx-save"></i>
          保存设置
        </span>
      </button>
    </div>

    <section class="settings-form-block mt-4">
      <div class="d-flex justify-content-between align-items-center mb-2">
        <h4 class="mb-0" style="font-size: 1rem;">AdGuard Home 重写记录（{{ records.length }}）</h4>
        <button
          type="button"
          class="settings-toolbar-btn settings-toolbar-btn-neutral"
          :disabled="loadingRecords"
          @click="loadRecords"
        >
          <span v-if="loadingRecords" class="spinner-border spinner-border-sm me-2"></span>
          <i v-else class="bx bx-refresh me-2"></i>刷新列表
        </button>
      </div>

      <p v-if="recordsHint" class="text-muted mb-2">{{ recordsHint }}</p>

      <div v-if="records.length" class="table-responsive">
        <table class="table table-sm align-middle">
          <thead>
            <tr>
              <th scope="col">域名</th>
              <th scope="col">解析地址</th>
              <th scope="col" style="width: 100px;">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="record in records" :key="`${record.domain}|${record.answer}`">
              <td class="text-break">{{ record.domain }}</td>
              <td>{{ record.answer }}</td>
              <td>
                <button
                  type="button"
                  class="btn btn-sm btn-outline-danger"
                  :disabled="deletingKey === `${record.domain}|${record.answer}`"
                  @click="removeRecord(record)"
                >
                  删除
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </form>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue';
import adguardApi, { type AdGuardDnsRecord } from '@/api/adguard';

const form = reactive({
    enabled: false,
    host: '',
    username: '',
    password: '',
    verify_tls: true,
});

const saving = ref(false);
const testing = ref(false);
const syncing = ref(false);
const loadingRecords = ref(false);
const deletingKey = ref('');
const savedEnabled = ref(false);
const records = ref<AdGuardDnsRecord[]>([]);
const recordsHint = ref('');
const feedback = ref<{ type: 'success' | 'danger'; text: string } | null>(null);

const PASSWORD_MASK = '********';
const DISABLED_RECORDS_HINT = 'AdGuard Home 同步未启用，保存并启用后可查看重写记录。';

const setFeedback = (type: 'success' | 'danger', text: string) => {
    feedback.value = { type, text };
};

const toMessage = (error: unknown, fallback: string) => {
    if (error && typeof error === 'object' && 'response' in error) {
        const resp = (error as { response?: { data?: { detail?: unknown; message?: unknown } } }).response;
        if (typeof resp?.data?.detail === 'string' && resp.data.detail) {
            return resp.data.detail;
        }
        if (typeof resp?.data?.message === 'string' && resp.data.message) {
            return resp.data.message;
        }
    }
    if (error instanceof Error && error.message) {
        return error.message;
    }
    return fallback;
};

const loadStatus = async (silentError = false) => {
    try {
        const status = await adguardApi.getStatus();
        form.enabled = Boolean(status.enabled);
        savedEnabled.value = form.enabled;
        form.host = status.host || '';
        form.username = status.username || '';
        form.verify_tls = status.verify_tls !== false;
        form.password = status.password || '';
    } catch (error) {
        if (!silentError) {
            setFeedback('danger', toMessage(error, '读取 AdGuard Home 配置失败'));
        }
    }
};

const loadRecords = async () => {
    if (!savedEnabled.value) {
        records.value = [];
        recordsHint.value = DISABLED_RECORDS_HINT;
        return;
    }
    loadingRecords.value = true;
    recordsHint.value = '';
    try {
        const result = await adguardApi.getRecords();
        records.value = result.records || [];
        if (!result.success) {
            recordsHint.value = result.message || '读取重写记录失败';
        } else if (!records.value.length) {
            recordsHint.value = '暂无重写记录，先保存配置后点击“立即同步”即可写入优选结果。';
        }
    } catch (error) {
        records.value = [];
        recordsHint.value = toMessage(error, '读取重写记录失败');
    } finally {
        loadingRecords.value = false;
    }
};

const saveSettings = async () => {
    saving.value = true;
    feedback.value = null;
    try {
        const result = await adguardApi.saveConfig({ ...form });
        setFeedback(result.success ? 'success' : 'danger', result.message || '配置已保存');
        if (result.success) {
            await loadStatus();
            await loadRecords();
        }
    } catch (error) {
        const message = toMessage(error, '保存 AdGuard Home 配置失败');
        setFeedback('danger', message);
        // 后端在“配置已保存，但连接测试失败”场景下已落盘新凭据，刷新脱敏状态避免明文残留输入框
        if (message.includes('配置已保存')) {
            await loadStatus(true);
        }
    } finally {
        saving.value = false;
    }
};

const testConnection = async () => {
    testing.value = true;
    feedback.value = null;
    try {
        const result = await adguardApi.testConnection({
            host: form.host,
            username: form.username,
            password: form.password === PASSWORD_MASK ? '' : form.password,
            verify_tls: form.verify_tls,
        });
        setFeedback(result.success ? 'success' : 'danger', result.message || '连接测试完成');
    } catch (error) {
        setFeedback('danger', toMessage(error, '连接测试失败'));
    } finally {
        testing.value = false;
    }
};

const syncNow = async () => {
    syncing.value = true;
    feedback.value = null;
    try {
        const result = await adguardApi.syncNow();
        const warnings = result.warnings?.length ? `（${result.warnings.length} 条提示：${result.warnings.slice(0, 3).join('；')}）` : '';
        setFeedback(result.success ? 'success' : 'danger', `${result.message || '同步完成'}${warnings}`);
        await loadRecords();
    } catch (error) {
        setFeedback('danger', toMessage(error, '同步失败'));
    } finally {
        syncing.value = false;
    }
};

const removeRecord = async (record: AdGuardDnsRecord) => {
    const key = `${record.domain}|${record.answer}`;
    deletingKey.value = key;
    feedback.value = null;
    try {
        const result = await adguardApi.deleteRecord(record.domain, record.answer);
        setFeedback(result.success ? 'success' : 'danger', result.message || '删除完成');
        await loadRecords();
    } catch (error) {
        setFeedback('danger', toMessage(error, '删除失败'));
    } finally {
        deletingKey.value = '';
    }
};

onMounted(async () => {
    await loadStatus();
    await loadRecords();
});
</script>

<style scoped>
/* 同步开关：桌面端显示右侧开关，移动端显示标题行内开关，避免同一开关重复渲染 */
.ikuai-toggle-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.ikuai-toggle-switch-mobile {
  display: none;
}

.ikuai-toggle-switch-desktop {
  display: inline-flex;
}

@media (max-width: 640px) {
  .ikuai-toggle-switch-desktop {
    display: none;
  }

  .ikuai-toggle-switch-mobile {
    display: inline-flex;
  }
}
</style>
