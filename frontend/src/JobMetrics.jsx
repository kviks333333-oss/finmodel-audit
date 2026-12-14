import React from 'react';

const tokenFormat = new Intl.NumberFormat('ru-RU');

function analysisDuration(job) {
  if (job.status === 'queued') return 'В очереди';
  if (job.status === 'cancelled' && !job.started_at) return 'Не запускался';

  const start = Date.parse(job.started_at);
  const end = job.status === 'running' ? Date.now() : Date.parse(job.finished_at);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return 'Нет данных';

  const seconds = Math.floor((end - start) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  return [hours > 0 && `${hours} ч`, (hours > 0 || minutes > 0) && `${minutes} мин`, `${seconds % 60} с`]
    .filter(Boolean).join(' ');
}

function tokenCount(job, report, loading) {
  if (job.mode === 'local') return '0';
  if (job.status === 'queued' || job.status === 'running') return 'После завершения';
  if (!report && loading && job.report_available) return 'Загружаем…';

  const usage = report?.usage;
  const total = usage?.total_tokens;
  if (!Number.isSafeInteger(total) || total < 0) return 'Нет данных';
  if (usage.missing_usage_responses > 0 || usage.estimated_tokens > 0) {
    return total > 0 ? `Не менее ${tokenFormat.format(total)}` : 'Нет данных';
  }
  return tokenFormat.format(total);
}

export default function JobMetrics({job, report, loading = false}) {
  return <dl className="job-metrics" aria-label="Показатели задачи">
    <div>
      <dt>{job.attempt > 1 ? 'Время последней попытки' : 'Время анализа'}</dt>
      <dd>{analysisDuration(job)}</dd>
    </div>
    <div>
      <dt>Токены GigaChat</dt>
      <dd title={job.mode === 'local' ? 'Локальная проверка выполняется без обращения к GigaChat' : undefined}>
        {tokenCount(job, report, loading)}
      </dd>
    </div>
  </dl>;
}
