<template>
  <SettingsPageShell
    page-title="AdGuard Home 同步"
    context-title="AdGuard Home 同步"
    description=""
    :loaded="loaded"
    :refreshing="false"
    :overview-cards="[]"
    :feedback="feedback"
    page-class="adguard-page-redesign"
    kicker=""
    :hide-context-panel="true"
    :hide-status-banner="true"
    @refresh="handleRefresh"
  >
    <div class="settings-section-shell">
      <article class="workspace-card settings-auth-card settings-cfst-card">
        <header class="workspace-card-header settings-auth-header">
          <div class="remote-sync-header-content">
            <div class="settings-card-heading">
              <div class="settings-card-title-row">
                <h3>AdGuard Home 同步</h3>
              </div>
              <p>将优选后的 PT / Tracker 域名以 DNS 重写（Rewrite）方式写入 AdGuard Home，适合由 AdGuard Home 接管内网 DNS 的场景。</p>
            </div>
          </div>
        </header>

        <div class="settings-auth-body">
          <AdGuardSyncSection />
        </div>
      </article>
    </div>
  </SettingsPageShell>
</template>

<script setup lang="ts">
import '@/assets/styles/settings.css';
import { ref } from 'vue';
import AdGuardSyncSection from '@/components/settings/adguard/AdGuardSyncSection.vue';
import SettingsPageShell from '@/components/settings/shared/SettingsPageShell.vue';
import type { PageFeedback } from '@/types/settings';

const loaded = ref(true);
const feedback: PageFeedback = { title: '', message: '', status: 'success' };

const handleRefresh = () => {
  loaded.value = true;
};
</script>
