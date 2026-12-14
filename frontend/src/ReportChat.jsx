import React, {useEffect, useState} from 'react';
import {api} from './api.js';
import {ArtifactLinks} from './ResearchReportView.jsx';
import SourceLinks from './SourceLinks.jsx';

function readPending(key) {
  try {
    const value = JSON.parse(sessionStorage.getItem(key));
    return typeof value?.request_id === 'string' && typeof value.question === 'string' ? value : null;
  } catch {
    return null;
  }
}

function savePending(key, value) {
  try {
    if (value) sessionStorage.setItem(key, JSON.stringify(value));
    else sessionStorage.removeItem(key);
  } catch {
    // A restricted browser may allow the request but disable session storage.
  }
}

function requestId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
}

export default function ReportChat({jobId, configured, onEvidence, onPublished}) {
  const endpoint = `/jobs/${encodeURIComponent(jobId)}/chat`;
  const storageKey = `finmodel-report-chat:${jobId}`;
  const panelId = `report-chat-${jobId}`;
  const [open, setOpen] = useState(false);
  const [turns, setTurns] = useState(null);
  const [revision, setRevision] = useState(0);
  const [historyError, setHistoryError] = useState('');
  const [pending, setPending] = useState(() => readPending(storageKey));
  const [question, setQuestion] = useState(pending?.question || '');
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState('');

  useEffect(() => {
    if (!open || sending) return;
    const controller = new AbortController();
    setHistoryError('');
    api(endpoint, {signal: controller.signal}).then(data => {
      if (!controller.signal.aborted) setTurns(data.turns);
    }).catch(error => {
      if (!controller.signal.aborted) setHistoryError(error.message || 'Не удалось загрузить историю.');
    });
    return () => controller.abort();
  }, [endpoint, open, sending, revision]);

  useEffect(() => {
    if (!pending || !turns?.some(turn => turn.request_id === pending.request_id)) return;
    savePending(storageKey, null);
    setPending(null);
    setQuestion(current => current.trim() === pending.question ? '' : current);
    setSendError('');
  }, [turns, pending, storageKey]);

  async function submit(event) {
    event.preventDefault();
    const text = question.trim();
    if (!text || sending || !turns || configured !== true) return;
    setSendError('');
    setSending(true);
    try {
      const request = pending?.question === text ? pending : {request_id: requestId(), question: text};
      setPending(request);
      savePending(storageKey, request);
      const completed = await api(endpoint, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(request),
      });
      if (completed.report_revision > completed.previous_revision) onPublished?.();
      setTurns(history => [...history.filter(turn => turn.request_id !== completed.request_id), completed]);
    } catch (error) {
      setSendError(error instanceof TypeError ? 'Связь с сервисом прервалась. Обновите историю или повторите отправку.' : error.message);
    } finally {
      setSending(false);
    }
  }

  return <section className="report-chat" aria-label="Вопросы по отчёту">
    <h2><button type="button" aria-expanded={open} aria-controls={panelId}
      onClick={() => setOpen(value => !value)}>Вопросы по отчёту</button></h2>
    <div id={panelId} className="chat-content" hidden={!open}>
      {open && <>
        <div className="chat-history-heading">
          <h3>История вопросов</h3>
          <button type="button" className="text-link" disabled={sending}
            onClick={() => setRevision(value => value + 1)}>Обновить историю</button>
        </div>
        {historyError && <p className="error" role="alert">{historyError}</p>}
        {!turns && !historyError && <p role="status">Загружаем историю…</p>}
        {turns?.length === 0 && <p className="chat-empty">По этой модели ещё нет ответов.</p>}
        {turns?.length > 0 && <ol className="chat-turns">{turns.map(turn =>
          <li key={turn.request_id}>
            <strong className="chat-question">{turn.question}</strong>
            <p className="chat-answer">{turn.answer}</p>
            {turn.affected_finding_ids?.length > 0 && <p>Изменённые выводы · {turn.affected_finding_ids.join(', ')}</p>}
            <SourceLinks items={turn.evidence} onSelect={onEvidence}/>
            <ArtifactLinks ids={turn.artifact_ids} jobId={jobId} onEvidence={onEvidence}/>
          </li>
        )}</ol>}
        <form onSubmit={submit}>
          <label htmlFor={panelId + '-question'}>Вопрос по этой модели</label>
          <textarea id={panelId + '-question'} rows={3} maxLength={2000} value={question}
            readOnly={sending} onChange={event => {setQuestion(event.target.value); setSendError('');}}
            aria-describedby={panelId + '-provider'}/>
          <p className="chat-provider" id={panelId + '-provider'}>{configured === false
            ? 'GigaChat не настроен. Сохранённые ответы доступны для просмотра.'
            : 'При отправке вопроса GigaChat использует данные отчёта и запрошенных ячеек. Токены расходуются отдельно от основного анализа.'}</p>
          {sendError && <p className="error" role="alert">{sendError}</p>}
          {pending && !sending && turns && !sendError && <p role="status">Вопрос отправлялся ранее. Обновите историю или повторите отправку.</p>}
          {sending && <p role="status">GigaChat проверяет данные модели…</p>}
          <button className="primary" type="submit" disabled={!turns || !question.trim() || sending || configured !== true}>
            {pending && pending.question === question.trim() && !sending ? 'Повторить отправку' : 'Отправить вопрос'}
          </button>
        </form>
      </>}
    </div>
  </section>;
}
