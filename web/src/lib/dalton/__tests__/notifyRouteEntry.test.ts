import { describe, it, expect } from 'vitest';
import { resolveNotifyRouteEntry } from '../notifyRouteEntry';

const AUTOMATION = {
  name: 'dalton-googl-earn-2026q1-t0',
  dalton_notify_category: 'earnings_t0',
} as const;

describe('resolveNotifyRouteEntry (backend key precedence)', () => {
  const routes = {
    'category:earnings_t0': ['feishu:chat:oc_from_category'],
    'dalton-googl-earn-2026q1-t0': ['feishu:user:ou_from_task'],
  };
  it('prefers the exact task name over the category key', () => {
    expect(resolveNotifyRouteEntry({ ...AUTOMATION }, routes)).toEqual({
      list: ['feishu:user:ou_from_task'],
      source: 'task',
    });
  });
  it('falls back to the category key when no task entry exists', () => {
    const withoutTask = { 'category:earnings_t0': routes['category:earnings_t0'] };
    expect(resolveNotifyRouteEntry({ ...AUTOMATION }, withoutTask)).toEqual({
      list: ['feishu:chat:oc_from_category'],
      source: 'category',
    });
  });
  it('returns null when neither exists', () => {
    expect(resolveNotifyRouteEntry({ ...AUTOMATION }, {})).toBeNull();
  });
  it('matches automation:<id> only for that task; the legacy name key is a fallback', () => {
    const taskB = { ...AUTOMATION, automation_id: 'auto-id-b' };
    expect(resolveNotifyRouteEntry(taskB, { 'automation:auto-id-a': ['weixin:user:wx_user_01'] })).toBeNull();
    expect(
      resolveNotifyRouteEntry(taskB, { 'dalton-googl-earn-2026q1-t0': ['feishu:user:ou_me_1'] }),
    ).toEqual({ list: ['feishu:user:ou_me_1'], source: 'task' });
  });
});
