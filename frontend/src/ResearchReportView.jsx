import React, {useState} from 'react';
import {api} from './api.js';
import SourceLinks from './SourceLinks.jsx';
import CalculationPaths from './CalculationPaths.jsx';

const LABELS = {fact:'Факт', assumption:'Предпосылка', issue:'Замечание к расчёту', scenario:'Условный сценарий', verified: 'Подтверждено', observation: 'Наблюдение', hypothesis: 'Гипотеза', not_verified: 'Не проверено', limitation: 'Ограничение'};

function Artifact({id, jobId, onEvidence}) {
  const [record, setRecord] = useState(null);
  const [error, setError] = useState('');
  const endpoint = `/jobs/${encodeURIComponent(jobId)}/artifacts/${encodeURIComponent(id)}`;
  async function opened(event) {
    if (!event.currentTarget.open || record) return;
    try { setRecord(await api(endpoint)); setError(''); }
    catch (err) { setError(err.message); }
  }
  return <details className="technical" onToggle={opened}><summary>Доказательство · {id}</summary>
    {error && <p role="alert">{error}</p>}
    {record && <>
      <pre>{JSON.stringify(record.result, null, 2)}</pre>
      <SourceLinks items={record.evidence} onSelect={onEvidence} maxVisible={8}/>
      {record.scenario_file && <a href={`/api${endpoint}/workbook`}>Скачать пересчитанную копию XLSX</a>}
      <p><a href={`/api${endpoint}`} target="_blank" rel="noreferrer">Полная запись расчёта</a></p>
    </>}
  </details>;
}

export function ArtifactLinks({ids, jobId, onEvidence}) {
  return ids?.map(id => <Artifact key={id} id={id} jobId={jobId} onEvidence={onEvidence}/>) || null;
}

const QUESTION_STATUS = {answered: 'Есть ответ', unresolved: 'Открытый вопрос', pending: 'Ожидает проверки'};

function QuestionReview({review, onEvidence}) {
  if (!review) return null;
  const items = review.items || [];
  const showOriginal = items.length !== 1 || items[0].question !== review.question;
  return <section className="stage-body question-review" aria-labelledby="research-question-title">
    <h2 id="research-question-title">Ответ на вопрос аналитика</h2>
    {showOriginal && <p>{review.question}</p>}
    {!items.length && <p>Ответ ожидает проверки.</p>}
    {items.map(item => <article key={item.id} className="research-finding">
      <h3>{item.question}</h3>
      <small>{QUESTION_STATUS[item.status]}</small>
      {item.answer && <p>{item.answer}</p>}
      <SourceLinks items={item.evidence} onSelect={onEvidence} maxVisible={6}/>
    </article>)}
  </section>;
}

export default function ResearchReportView({report, jobId, onEvidence}) {
  const research = report.research;
  const revision = research.revision;
  return <article className="report-view research-report">
    <header><h2>Заключение по модели</h2><p>{research.purpose}</p>
      <SourceLinks items={research.purpose_evidence} onSelect={onEvidence} maxVisible={6}/>
      <small>Редакция {revision}</small>
      {revision > 1 && <details><summary>Предыдущие редакции</summary>
        {Array.from({length: revision - 1}, (_, i) => <p key={i}><a href={`/api/jobs/${jobId}/download?format=html&revision=${i + 1}`}>Скачать редакцию {i + 1}</a></p>)}</details>}
    </header>
    {research.completion === 'partial' && <p className="notice" role="status">Частичный отчёт. Ниже указаны границы выполненной проверки.</p>}
    <QuestionReview review={report.question_review} onEvidence={onEvidence}/>
    <CalculationPaths paths={report.calculation_paths} onEvidence={onEvidence}/>
    {report.stages.map(stage => <section className="stage-body" key={stage.id}>
      <h2>{stage.title}</h2><p>{stage.summary}</p>
      {stage.observations.map(item => <article className="research-finding" key={item.finding_id}>
        <small>{LABELS[item.kind] || LABELS[item.status] || item.status} · {item.finding_id}</small>
        <h3>{item.title}</h3><p>{item.detail}</p>
        {item.impact && item.impact !== 'not_assessed' && <p>{item.impact}</p>}
        <SourceLinks items={item.evidence} onSelect={onEvidence} maxVisible={6}/>
        <ArtifactLinks ids={item.artifact_ids} jobId={jobId} onEvidence={onEvidence}/>
      </article>)}
      {stage.limitations?.length > 0 && <ul>{stage.limitations.map((text, i) => <li key={i}>{text}</li>)}</ul>}
    </section>)}
    {report.research_actions?.length > 0 && <details className="technical"><summary>Действия агента</summary>
      <ol>{report.research_actions.map(action => <li key={action.call}><code>{action.tool || 'Ответ модели'}</code>
        {action.plan && <ul>{action.plan.map((item, i) => <li key={i}>{item.content} · {({pending:'запланировано', in_progress:'в работе', completed:'выполнено'})[item.status] || item.status}</li>)}</ul>}</li>)}</ol>
    </details>}
    {research.open_questions?.length > 0 && <section><h2>Открытые вопросы</h2><ul>{research.open_questions.map((q, i) => <li key={i}>{q}</li>)}</ul></section>}
  </article>;
}
