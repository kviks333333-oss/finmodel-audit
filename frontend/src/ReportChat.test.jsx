import React from 'react';
import {act, cleanup, fireEvent, render, screen, waitFor, within} from '@testing-library/react';
import {afterEach, expect, test, vi} from 'vitest';
import App from './App.jsx';
import ReportChat from './ReportChat.jsx';

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  vi.unstubAllGlobals();
});

const turn = {request_id: 'history', question: 'Чему равен денежный поток?',
  answer: 'Сохранённое значение — 42 млн руб.', evidence: [{sheet: 'DCF', cell: 'E39'}]};
const job = {id: 'audit', filename: 'audit.xlsx', status: 'completed', mode: 'local', report_available: true};
function response(data, ok = true) {
  return {ok, json: async () => data};
}
function openChat() {
  fireEvent.click(screen.getByRole('button', {name: 'Вопросы по отчёту'}));
}
function typeQuestion(value) {
  fireEvent.change(screen.getByRole('textbox', {name: 'Вопрос по этой модели'}), {target: {value}});
}

test('completed local report opens saved history and the original Excel cell with GigaChat disabled', async () => {
  const fetcher = vi.fn(async (url, options) => {
    if (url === '/api/health') return response({provider: {configured: false}});
    if (url === '/api/jobs') return response({jobs: [job]});
    if (url === '/api/jobs/audit') return response(job);
    if (url === '/api/jobs/audit/report') return response({stages: []});
    if (url === '/api/jobs/audit/chat' && !options.method) return response({turns: [turn]});
    if (url === '/api/jobs/audit/cells?sheet=DCF&range=E39') return response({cells: [{cell: 'E39', value: 42, formula: '=E37+E38'}]});
    throw Error('Unexpected ' + url);
  });
  vi.stubGlobal('fetch', fetcher);
  render(<App/>);
  fireEvent.click(await screen.findByRole('button', {name: /audit.xlsx/}));
  openChat();
  expect(await screen.findByText(turn.answer)).toBeTruthy();
  typeQuestion('Следующий вопрос');
  expect(screen.getByText(/GigaChat не настроен/)).toBeTruthy();
  expect(screen.getByRole('button', {name: 'Отправить вопрос'}).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', {name: 'DCF!E39'}));
  const drawer = within(await screen.findByRole('dialog', {name: 'Источник в Excel'}));
  expect(await drawer.findByText('=E37+E38')).toBeTruthy();
  expect(fetcher.mock.calls.some(([, opts]) => opts?.method === 'POST')).toBe(false);
});

test('a transport failure keeps the question and id for explicit retry after a reload', async () => {
  const requests = [];
  const turns = [];
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    expect(url).toBe('/api/jobs/audit/chat');
    if (options?.method !== 'POST') return response({turns: [...turns]});
    const request = JSON.parse(options.body);
    requests.push(request);
    if (requests.length === 1) throw new TypeError('Failed to fetch');
    const completed = {...request, answer: 'Ответ по данным книги', evidence: []};
    turns.push(completed);
    return response(completed);
  }));
  const {unmount} = render(<ReportChat jobId="audit" configured/>);
  openChat();
  await screen.findByText(/ещё нет ответов/);
  expect(screen.getByText(/При отправке вопроса GigaChat/)).toBeTruthy();
  typeQuestion('  Есть ли данные? ');
  fireEvent.click(screen.getByRole('button', {name: 'Отправить вопрос'}));
  expect(await screen.findByRole('alert')).toBeTruthy();
  unmount();
  render(<ReportChat jobId="audit" configured/>);
  openChat();
  await screen.findByText(/ещё нет ответов/);
  expect(requests).toHaveLength(1);
  expect(screen.getByRole('textbox').value).toBe('Есть ли данные?');
  fireEvent.click(screen.getByRole('button', {name: 'Повторить отправку'}));
  expect(await screen.findByText('Ответ по данным книги')).toBeTruthy();
  expect(requests).toHaveLength(2);
  expect(requests[0]).toEqual(requests[1]);
  expect(requests[1].request_id).toMatch(/^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/iu);
  await waitFor(() => expect(screen.getByRole('textbox').value).toBe(''));
});

test('a pending answer stays in its original job when the user opens a different report', async () => {
  const other = {...job, id: 'other', filename: 'other.xlsx'};
  let finish;
  const firstTurns = [];
  const fetcher = vi.fn(async (url, options) => {
    if (url === '/api/health') return response({provider: {configured: true}});
    if (url === '/api/jobs') return response({jobs: [job, other]});
    if (url === '/api/jobs/audit') return response(job);
    if (url === '/api/jobs/other') return response(other);
    if (url.endsWith('/report')) return response({});
    if (url === '/api/jobs/other/chat' && !options?.method) return response({turns: []});
    if (url === '/api/jobs/audit/chat') {
      if (options?.method !== 'POST') return response({turns: [...firstTurns]});
      const request = JSON.parse(options.body);
      return new Promise(resolve => {
        finish = () => {
          const completed = {...request, answer: 'Только для первой книги.', evidence: []};
          firstTurns.push(completed);
          resolve(response(completed));
        };
      });
    }
    throw Error('Unexpected ' + url);
  });
  vi.stubGlobal('fetch', fetcher);
  render(<App/>);
  fireEvent.click(await screen.findByRole('button', {name: /audit.xlsx/}));
  openChat();
  await screen.findByText(/ещё нет ответов/);
  typeQuestion('Что показывает первая книга?');
  fireEvent.click(screen.getByRole('button', {name: 'Отправить вопрос'}));
  expect(screen.getByRole('button', {name: 'Отправить вопрос'}).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', {name: /other.xlsx/}));
  openChat();
  await screen.findByText(/ещё нет ответов/);
  await act(async () => finish());
  expect(screen.queryByText('Только для первой книги.')).toBeNull();
  expect(screen.getByRole('textbox').value).toBe('');
  fireEvent.click(screen.getByRole('button', {name: /audit.xlsx/}));
  openChat();
  expect(await screen.findByText('Только для первой книги.')).toBeTruthy();
  await waitFor(() => expect(screen.getByRole('textbox').value).toBe(''));
  expect(fetcher.mock.calls.filter(([, opts]) => opts?.method === 'POST')).toHaveLength(1);
});

test('history can be reloaded after an error and a concurrent question never replaces saved answers', async () => {
  let historyReads = 0;
  const requests = [];
  const conflict = 'По этой задаче уже обрабатывается другой вопрос.';
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (options.method === 'POST') {
      requests.push(JSON.parse(options.body));
      return response({detail: conflict}, false);
    }
    if (++historyReads === 1) return response({detail: 'Ошибка чтения истории'}, false);
    return response({turns: [turn]});
  }));
  render(<ReportChat jobId="audit" configured/>);
  openChat();
  await screen.findByText('Ошибка чтения истории');
  fireEvent.click(screen.getByRole('button', {name: 'Обновить историю'}));
  await screen.findByText(turn.answer);
  typeQuestion('Уточнить расчёт');
  fireEvent.click(screen.getByRole('button', {name: 'Отправить вопрос'}));
  expect(await screen.findByText(conflict)).toBeTruthy();
  expect(screen.getByText(turn.answer)).toBeTruthy();
  expect(screen.getByRole('textbox').value).toBe('Уточнить расчёт');
  expect(requests).toHaveLength(1);
});
