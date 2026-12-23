import api from './axios';

export interface AdGuardConfig {
    enabled: boolean;
    host: string;
    username: string;
    password: string;
    verify_tls: boolean;
    multi_ip: number;
}

export interface AdGuardDnsRecord {
    domain: string;
    answer: string;
    enabled?: boolean;
}

export interface AdGuardActionResult {
    success: boolean;
    message: string;
    synced_count?: number;
    warnings?: string[];
}

export interface AdGuardRecordListResult {
    success: boolean;
    message?: string;
    records: AdGuardDnsRecord[];
}

const BASE = '/adguard';

export const adguardApi = {
    /** 获取配置状态（密码为掩码） */
    async getStatus(): Promise<AdGuardConfig> {
        const res = await api.get(`${BASE}/status`);
        return res.data as AdGuardConfig;
    },

    /** 保存配置（密码留空或为掩码时保留原密码） */
    async saveConfig(payload: Partial<AdGuardConfig>): Promise<AdGuardActionResult> {
        const res = await api.post(`${BASE}/save`, payload);
        return res.data as AdGuardActionResult;
    },

    /** 测试连接 */
    async testConnection(payload?: Partial<AdGuardConfig>): Promise<AdGuardActionResult> {
        const res = await api.post(`${BASE}/test`, payload ?? {});
        return res.data as AdGuardActionResult;
    },

    /** 获取 DNS 重写记录 */
    async getRecords(): Promise<AdGuardRecordListResult> {
        const res = await api.get(`${BASE}/records`);
        return res.data as AdGuardRecordListResult;
    },

    /** 手动立即同步（复用 CFST 缓存结果） */
    async syncNow(): Promise<AdGuardActionResult> {
        const res = await api.post(`${BASE}/sync-now`);
        return res.data as AdGuardActionResult;
    },

    /** 同步指定 hosts 列表 */
    async syncHosts(hosts: Array<{ domain: string; ip: string }>): Promise<AdGuardActionResult> {
        const res = await api.post(`${BASE}/sync`, hosts);
        return res.data as AdGuardActionResult;
    },

    /** 删除指定重写记录 */
    async deleteRecord(domain: string, answer: string): Promise<AdGuardActionResult> {
        const res = await api.post(`${BASE}/delete-record`, { domain, answer });
        return res.data as AdGuardActionResult;
    },
};

export default adguardApi;
