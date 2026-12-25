/**
 * 项目概览的接口调用（`docs/项目配置规范.md` §11）：汇总、项目级卡片集合、按用户保存的卡片摆放与图表卡的指标（目录 / 取数）。
 *
 * 一律经 lib/api.ts 的 `apiRequest`；路径前缀 `/api/v1/projects/{projectId}`。读接口都只要 `project.view`；
 * 布局（个人摆放）的保存也只要 `project.view`，卡片集合的保存要求 `project.overview.manage`
 * （服务端强校验；前端按 composition 下发的同一能力位显隐入口）。两个 PUT 都以 `readOnly` 调用：
 * 不改插件承载的业务数据，不派发 WRITE_SUCCEEDED_EVENT（通知中心不必白刷一次未读数）。
 */
import { apiRequest } from '../../../lib/api';
import type {
  OverviewCardSet,
  OverviewCardsResponse,
  OverviewLayout,
  OverviewLayoutResponse,
  OverviewMetricData,
  OverviewMetricsMeta,
  OverviewSummary,
} from './types';

const BASE = '/api/v1/projects';
const enc = encodeURIComponent;

/** 接口签名：实现对象按它做类型检查，返回类型写错即编译错误。 */
interface OverviewApi {
  summary(pid: string): Promise<OverviewSummary>;
  metricsMeta(pid: string): Promise<OverviewMetricsMeta>;
  metricData(pid: string, metricKey: string, versionId?: string | null): Promise<OverviewMetricData>;
  getCards(pid: string): Promise<OverviewCardsResponse>;
  putCards(pid: string, cards: OverviewCardSet, version: number | null): Promise<OverviewCardsResponse>;
  getLayout(pid: string): Promise<OverviewLayoutResponse>;
  putLayout(pid: string, layout: OverviewLayout): Promise<OverviewLayoutResponse>;
}

export const overviewApi: OverviewApi = {
  summary(pid) {
    return apiRequest<OverviewSummary>(`${BASE}/${enc(pid)}/overview`);
  },
  /** 指标目录：系统 + 按插件分组（本项目不可用的插件不列出）。 */
  metricsMeta(pid) {
    return apiRequest<OverviewMetricsMeta>(`${BASE}/${enc(pid)}/overview/metrics`);
  },
  /** 单条指标的当前值；`versionId` 是顶栏版本范围的生效版本（系统指标忽略它）。 */
  metricData(pid, metricKey, versionId) {
    const query = versionId ? `?metric=${enc(metricKey)}&versionId=${enc(versionId)}` : `?metric=${enc(metricKey)}`;
    return apiRequest<OverviewMetricData>(`${BASE}/${enc(pid)}/overview/metrics/data${query}`);
  },
  /** 项目级卡片集合：全员共享同一套图表卡；从没存过时 `cards` 为 null。 */
  getCards(pid) {
    return apiRequest<OverviewCardsResponse>(`${BASE}/${enc(pid)}/overview/cards`);
  },
  /** 乐观锁保存：`version` 必须是 GET 读到的那份，被别人改过即 409 `cards_version_conflict`。 */
  putCards(pid, cards, version) {
    return apiRequest<OverviewCardsResponse>(`${BASE}/${enc(pid)}/overview/cards`, {
      method: 'PUT',
      json: { cards, version },
      readOnly: true,
    });
  },
  getLayout(pid) {
    return apiRequest<OverviewLayoutResponse>(`${BASE}/${enc(pid)}/overview/layout`);
  },
  /** 最后写入胜：整体覆盖这个用户在这个项目上的摆放偏好。 */
  putLayout(pid, layout) {
    return apiRequest<OverviewLayoutResponse>(`${BASE}/${enc(pid)}/overview/layout`, {
      method: 'PUT',
      json: { layout },
      readOnly: true,
    });
  },
};
