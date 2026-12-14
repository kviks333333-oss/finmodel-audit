import React from 'react';

const location = node => node.sheet + '!' + node.cell;
const saved = node => node.value == null ? (node.formula ? 'Нет сохранённого результата' : 'Пусто') : String(node.value);

function CellLink({node, path, onEvidence}) {
  const ref = {sheet:node.sheet, cell:node.cell, source:path.source, source_version:path.source_version};
  return <button type="button" onClick={() => onEvidence?.(ref)}>{location(node)}</button>;
}

export default function CalculationPaths({paths, onEvidence}) {
  if (!paths?.length) return null;
  return <section className="stage-body calculation-paths"><h2>Цепочки расчётов</h2>
    <p>Стрелка ведёт от входной ячейки к формуле, которая на неё ссылается. Условная формула может использовать только одну из ветвей.</p>
    {paths.map(path => <article className="research-finding" key={path.artifact_id}>
      <h3>{path.source !== 'main' && path.source + ' · '}{location(path.anchor)} · {saved(path.anchor)}</h3>
      <p>{path.chain.map(i => location(path.nodes[i])).join(' → ')}</p>
      <p>{path.reconciliation_summary} {typeof path.reconciliation.recomputed === 'number' && <>Получено {String(path.reconciliation.recomputed)}.</>}</p>
      {path.coverage_notes.map(note => <p key={note}>{note}</p>)}
      <details><summary>Ячейки, значения и формулы</summary>
        <div className="path-table"><table><thead><tr><th>Ячейка и соседние подписи</th><th>Значение и формат</th><th>Формула и показанные входы</th></tr></thead>
          <tbody>{path.nodes.map((node, i) => {
            const inputs = path.edges.filter(edge => edge.to === i).map(edge => path.nodes[edge.from]);
            return <tr key={node.id}><td><CellLink node={node} path={path} onEvidence={onEvidence}/>
              {node.nearby_labels?.map(label => <small key={label.cell}>{label.cell} · {String(label.value)}</small>)}</td>
              <td>{saved(node)}{node.number_format && <small>{node.number_format}</small>}</td>
              <td>{node.formula && <code>{node.formula}</code>}{node.clipped && <small>Запись сокращена</small>}
                {inputs.map(input => <CellLink key={input.id} node={input} path={path} onEvidence={onEvidence}/>)}</td></tr>;
          })}</tbody>
        </table></div>
      </details>
    </article>)}
  </section>;
}
