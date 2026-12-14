import React from 'react';
import {afterEach, expect, test, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {UploadPanel} from './App.jsx';
import ResearchReportView from './ResearchReportView.jsx';

afterEach(() => {cleanup(); vi.unstubAllGlobals();});

test('sends the goal and supporting workbooks only in the GigaChat mode', async () => {
  const fetch = vi.fn().mockResolvedValue({ok:true, json:async () => ({id:'job'})});
  vi.stubGlobal('fetch', fetch);
  render(<UploadPanel configured onCreated={() => {}}/>);
  fireEvent.change(screen.getByLabelText('Финансовая модель Excel'), {target:{files:[new File(['a'],'book.xlsx')]}});
  fireEvent.change(screen.getByLabelText(/Цель исследования/), {target:{value:' Проверить платежи '}});
  fireEvent.change(screen.getByLabelText(/Дополнительные книги/), {target:{files:[new File(['b'],'registry.xlsx')]}});
  fireEvent.click(screen.getByRole('button', {name:/Запустить анализ/}));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  const body = fetch.mock.calls[0][1].body;
  expect(body.get('goal')).toBe('Проверить платежи');
  expect(body.getAll('attachments').map(file => file.name)).toEqual(['registry.xlsx']);
  fireEvent.click(screen.getByRole('radio', {name:/Локальная проверка/}));
  fireEvent.click(screen.getByRole('button', {name:/Запустить анализ/}));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  expect([...fetch.mock.calls[1][1].body.keys()]).toEqual(['file','mode']);
});

test('renders partial research, versioned evidence and previous edition', () => {
  const ref = {sheet:'График',cell:'D5',source:'registry.xlsx',source_version:'123'};
  const onEvidence=vi.fn();
  const report = {research:{purpose:'Остаток на конец месяца',revision:2,completion:'partial',open_questions:['Ожидается выписка']},
    stages:[{id:'audit',title:'Аудит расчётов',summary:'Доступен график платежей',limitations:[],observations:[
      {finding_id:'f1',title:'Дата возврата',detail:'Срок указан в графике.',status:'observation',evidence:[ref],artifact_ids:[]}
    ]}]};
  render(<ResearchReportView report={report} jobId="test" onEvidence={onEvidence}/>);
  expect(screen.getByRole('status').textContent).toContain('Частичный отчёт');
  fireEvent.click(screen.getByRole('button', {name:'registry.xlsx · График!D5'}));
  expect(onEvidence).toHaveBeenCalledWith(ref);
  expect(screen.getByText('Скачать редакцию 1').getAttribute('href')).toBe('/api/jobs/test/download?format=html&revision=1');
  expect(screen.getByText('Ожидается выписка')).toBeTruthy();
  expect(screen.queryByRole('heading', {name:'Ответ на вопрос аналитика'})).toBeNull();
});

test('the original question precedes its ordered answers and versioned cells open in the normal viewer', () => {
  const ref = {sheet:'График', cell:'E12', source:'main', source_version:'abc', value:0};
  const onEvidence = vi.fn();
  const report = {research:{purpose:'Сравнение', revision:1, completion:'partial', open_questions:[]},
    question_review:{question:'Каков результат и чем он объясняется?', complete:false, items:[
      {id:'q1', question:'Какова разница?', status:'answered', answer:'Разница — 0.', evidence:[ref]},
      {id:'q2', question:'Какова причина?', status:'unresolved', answer:'Требуется расшифровка.'},
      {id:'q3', question:'За какой период?', status:'pending'},
    ]}, stages:[]};
  render(<ResearchReportView report={report} jobId="job" onEvidence={onEvidence}/>);
  expect(screen.getByRole('region', {name:'Ответ на вопрос аналитика'}).textContent)
    .toContain('Каков результат и чем он объясняется?');
  expect(screen.getAllByRole('heading', {level:3}).map(node => node.textContent))
    .toEqual(['Какова разница?', 'Какова причина?', 'За какой период?']);
  expect(screen.getByText('Разница — 0.')).toBeTruthy();
  expect(screen.getByText('Открытый вопрос')).toBeTruthy();
  expect(screen.getByText('Ожидает проверки')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', {name:'График!E12'}));
  expect(onEvidence).toHaveBeenCalledWith(ref);
});

test('shows only traced paths and opens a version-bound source cell from their formulas', () => {
  const onEvidence = vi.fn();
  const nodes = [{id:'root',sheet:'Forecast',cell:'G8',value:9,formula:'=B1+2',nearby_labels:[{cell:'A8',value:'Cash available'}]},
    {id:'input',sheet:'Forecast',cell:'B1',value:7}];
  const path = {artifact_id:'path-id',anchor:nodes[0],source:'support.xlsx',source_version:'abc',nodes,edges:[{from:1,to:0}],
    chain:[1,0],coverage_notes:['Показана часть цепочки.'],reconciliation:{recomputed:9},reconciliation_summary:'Совпало.'};
  const report = {research:{purpose:'Заключение',revision:1,open_questions:[]},stages:[]};
  const {rerender} = render(<ResearchReportView jobId="job" report={report} onEvidence={onEvidence}/>);
  expect(screen.queryByText('Цепочки расчётов')).toBeNull();
  rerender(<ResearchReportView jobId="job" report={{...report,calculation_paths:[path]}} onEvidence={onEvidence}/>);
  expect(screen.getByText('Forecast!B1 → Forecast!G8')).toBeTruthy();
  fireEvent.click(screen.getByText('Ячейки, значения и формулы'));
  expect(screen.getByText('=B1+2')).toBeTruthy();
  expect(screen.getByText('A8 · Cash available')).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:'Forecast!G8'}));
  expect(onEvidence).toHaveBeenCalledWith({sheet:'Forecast',cell:'G8',source:'support.xlsx',source_version:'abc'});
});

test('opens the cited decision source even when the other report sections remain partial', () => {
  const open = vi.fn();
  const ref = {sheet:'Decision',cell:'G9',source:'main',source_version:'frozen'};
  render(<ResearchReportView jobId="job" onEvidence={open} report={{research:{
    purpose:'Модель определяет распределяемый остаток.',purpose_evidence:[ref],
    revision:1,completion:'partial',open_questions:[]},stages:[]}}/>);
  expect(screen.getByText('Модель определяет распределяемый остаток.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:'Decision!G9'}));
  expect(open).toHaveBeenCalledWith(ref);
});
