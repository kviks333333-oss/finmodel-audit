import React from 'react';
import {act, cleanup, fireEvent, render, screen} from '@testing-library/react';
import {afterEach, expect, test, vi} from 'vitest';
import App from './App.jsx';
import JobMetrics from './JobMetrics.jsx';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const completedJob = {
  id: 'first',
  filename: 'first.xlsx',
  mode: 'gigachat',
  status: 'completed',
  report_available: true,
  created_at: '2026-11-25T10:00:00Z',
  started_at: '2026-11-25T10:10:00Z',
  finished_at: '2026-11-25T10:12:19Z',
};

function metric(label) {
  const term = screen.getByText(label, {selector: 'dt'});
  return term.nextElementSibling.textContent.replace(/\s+/gu, ' ').trim();
}

test('shows worker processing time without the queue wait and the provider token total', () => {
  render(<JobMetrics job={completedJob} report={{usage: {total_tokens: 165612}}}/>);
  expect(metric('Время анализа')).toBe('2 мин 19 с');
  expect(metric('Токены GigaChat')).toBe('165 612');
});

test('local analysis uses no GigaChat tokens even without a saved usage record', () => {
  render(<JobMetrics job={{...completedJob, mode: 'local'}} report={{}}/>);
  expect(metric('Токены GigaChat')).toBe('0');
});

test('distinguishes missing counts, genuine zero, and partially confirmed usage', () => {
  const {rerender} = render(<JobMetrics job={completedJob} report={{}}/>);
  expect(metric('Токены GigaChat')).toBe('Нет данных');
  rerender(<JobMetrics job={completedJob} report={{usage: {total_tokens: 0}}}/>);
  expect(metric('Токены GigaChat')).toBe('0');
  rerender(<JobMetrics job={completedJob} report={{usage: {
    total_tokens: 1250, missing_usage_responses: 1, estimated_tokens: 250,
  }}}/>);
  expect(metric('Токены GigaChat')).toMatch(/не менее 1 250/i);
  rerender(<JobMetrics job={completedJob} report={{usage: {
    total_tokens: 0, missing_usage_responses: 2, estimated_tokens: 350,
  }}}/>);
  expect(metric('Токены GigaChat')).toBe('Нет данных');
});

test('a queued job does not present wait time or unavailable usage as measured values', () => {
  const job = {...completedJob, status: 'queued', started_at: null, finished_at: null, report_available: false};
  render(<JobMetrics job={job} report={null}/>);
  expect(metric('Время анализа')).toBe('В очереди');
  expect(metric('Токены GigaChat')).toBe('После завершения');
});

test('running time counts from the start of processing and an unstarted cancellation has no duration', () => {
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-11-25T10:11:03Z'));
  const job = {...completedJob, status: 'running', finished_at: null, report_available: false};
  const {rerender} = render(<JobMetrics job={job} report={null}/>);
  expect(metric('Время анализа')).toBe('1 мин 3 с');
  expect(metric('Токены GigaChat')).toBe('После завершения');
  rerender(<JobMetrics job={{...job, status: 'cancelled', started_at: null}} report={null}/>);
  expect(metric('Время анализа')).toBe('Не запускался');
});

test('retry duration is labelled as the last attempt and its report retains accumulated tokens', () => {
  render(<JobMetrics job={{...completedJob, attempt: 2}} report={{usage: {total_tokens: 18420}}}/>);
  expect(metric('Время последней попытки')).toBe('2 мин 19 с');
  expect(metric('Токены GigaChat')).toBe('18 420');
});

test('switching jobs clears the previous token count while the new report loads', async () => {
  const second = {...completedJob, id: 'second', filename: 'second.xlsx'};
  let resolveSecondReport;
  const pendingSecondReport = new Promise(resolve => { resolveSecondReport = resolve; });
  const responses = new Map([
    ['/api/health', {provider: {configured: true}}],
    ['/api/jobs', {jobs: [completedJob, second]}],
    ['/api/jobs/first', completedJob],
    ['/api/jobs/second', second],
    ['/api/jobs/first/report', {usage: {total_tokens: 110}}],
    ['/api/jobs/second/report', pendingSecondReport],
  ]);
  vi.stubGlobal('fetch', vi.fn(async url => {
    if (!responses.has(url)) throw new Error(`Unexpected request ${url}`);
    return {ok: true, json: () => Promise.resolve(responses.get(url))};
  }));
  render(<App/>);
  fireEvent.click(await screen.findByRole('button', {name: /first\.xlsx/}));
  await screen.findByText('110', {selector: 'dd'});
  fireEvent.click(screen.getByRole('button', {name: /second\.xlsx/}));
  expect(metric('Токены GigaChat')).not.toBe('110');
  await act(async () => { resolveSecondReport({usage: {total_tokens: 225}}); });
  expect(metric('Токены GigaChat')).toBe('225');
});
