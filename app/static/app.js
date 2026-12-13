/* Frontend nativo (sin frameworks pesados) para Radar de Compra de Cartera Colombia */

let latestResult = null;

function formatThousandsCO(raw) {
  const digits = String(raw ?? '').replace(/[^\d]/g, '');
  if (!digits) return '';
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, '.');
}

function parseCopInput(raw) {
  const digits = String(raw ?? '').replace(/[^\d]/g, '');
  return digits ? Number(digits) : 0;
}

function setupCopInputs() {
  document.querySelectorAll('input[data-cop-input="true"]').forEach((input) => {
    input.value = formatThousandsCO(input.value);
    input.addEventListener('input', () => {
      const prevLen = input.value.length;
      const cursor = input.selectionStart ?? prevLen;
      const rightOffset = prevLen - cursor;
      const formatted = formatThousandsCO(input.value);
      input.value = formatted;
      const nextCursor = Math.max(0, formatted.length - rightOffset);
      try {
        input.setSelectionRange(nextCursor, nextCursor);
      } catch {}
    });
    input.addEventListener('blur', () => {
      if (!input.value.trim() && !input.required) {
        input.value = '0';
      }
    });
  });
}

async function loadEntities() {
  const list = document.getElementById('sfc-entities-list');
  if (!list) return;
  try {
    const res = await fetch('/api/entities');
    if (!res.ok) return;
    const data = await res.json();
    const entities = data.entities || [];
    list.innerHTML = entities.map((name) => `<option value="${escapeHtml(name)}"></option>`).join('');
  } catch {
    // Silencioso: el input sigue funcionando como texto libre si falla la red
  }
}

function formatCOP(amount) {
  const rounded = Math.round(Number(amount || 0));
  const sign = rounded < 0 ? '-' : '';
  const digits = Math.abs(rounded).toString().replace(/\B(?=(\d{3})+(?!\d))/g, '.');
  return `${sign}$${digits}`;
}

function formatPct(val) {
  return `${Number(val || 0).toFixed(2)}%`;
}

function stripMarkdownBold(str) {
  return String(str ?? '').replace(/\*\*(.*?)\*\*/g, '$1');
}

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

// ---------------------------------------------------------------------------
// Inicialización de salud y pestañas
// ---------------------------------------------------------------------------

async function loadHealth() {
  const badge = document.getElementById('sfc-cutoff-badge');
  try {
    const res = await fetch('/api/health');
    const data = await res.json();
    if (data.db_available && data.db_max_fecha_corte) {
      badge.innerHTML = `<span class="h-2 w-2 rounded-full bg-brand-500"></span> Corte oficial SFC: <strong>${escapeHtml(data.db_max_fecha_corte)}</strong>`;
    } else {
      badge.innerHTML = `<span class="h-2 w-2 rounded-full bg-amber-400"></span> DuckDB no cargada`;
    }
  } catch {
    badge.textContent = 'API desconectada';
  }
}

function setupTabs() {
  const buttons = document.querySelectorAll('.tab-btn');
  const forms = {
    manual: document.getElementById('manual-form'),
    statement: document.getElementById('statement-form'),
    pdf: document.getElementById('pdf-form'),
  };

  buttons.forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.tab;
      buttons.forEach((b) => {
        const active = b.dataset.tab === target;
        b.classList.toggle('bg-brand-600', active);
        b.classList.toggle('text-white', active);
        b.classList.toggle('text-slate-400', !active);
      });
      Object.entries(forms).forEach(([key, form]) => {
        form.classList.toggle('hidden', key !== target);
      });
      hideError();
    });
  });
}

function showLoading(isLoading) {
  document.getElementById('form-loading').classList.toggle('hidden', !isLoading);
}

function showError(msg) {
  const el = document.getElementById('form-error');
  el.textContent = msg;
  el.classList.remove('hidden');
}

function hideError() {
  document.getElementById('form-error').classList.add('hidden');
}

// ---------------------------------------------------------------------------
// Renderizado de resultados
// ---------------------------------------------------------------------------

function renderResults(data) {
  latestResult = data;
  document.getElementById('empty-state').classList.add('hidden');
  document.getElementById('results-container').classList.remove('hidden');

  // Banner PII
  const piiBanner = document.getElementById('pii-banner');
  if (data.pii_redactions_count > 0) {
    const details = Object.entries(data.pii_redactions_by_type || {})
      .map(([k, v]) => `${k}: ${v}`)
      .join(', ');
    document.getElementById('pii-banner-text').textContent =
      `Privacidad verificada: se redactaron ${data.pii_redactions_count} datos personales en memoria volátil (${details}).`;
    piiBanner.classList.remove('hidden');
  } else {
    piiBanner.classList.add('hidden');
  }

  // Tarjeta compartible
  const card = data.negotiation.shareable_card;
  document.getElementById('card-cutoff').textContent = `Corte SFC: ${card.fecha_corte_sfc}`;
  document.getElementById('card-headline').textContent = card.headline;
  document.getElementById('card-subtitle').textContent =
    `${card.credit_category_label} · Referente: ${card.target_entity} (${Math.round(card.rate_spread_bps)} pbs de diferencial)`;
  document.getElementById('card-rate-current').textContent = `${formatPct(card.current_rate_ea_pct)} E.A.`;
  document.getElementById('card-rate-target').textContent = `${formatPct(card.target_rate_ea_pct)} E.A.`;
  document.getElementById('card-monthly-drop').textContent =
    card.monthly_payment_reduction_cop > 0 ? formatCOP(card.monthly_payment_reduction_cop) : 'Sin alivio';
  document.getElementById('card-months-saved').textContent =
    card.months_saved > 0 ? `${card.months_saved} meses` : '0 meses';
  document.getElementById('card-disclaimer').textContent = card.disclaimer_short;

  // Diagnóstico
  document.getElementById('diag-executive').textContent = data.negotiation.executive_diagnosis;
  document.getElementById('diag-rationale').textContent = data.negotiation.scenario_recommendation_rationale;
  const notes = (data.extracted_credit && data.extracted_credit.extraction_notes) || [];
  let notesBox = document.getElementById('extraction-notes-box');
  if (!notesBox) {
    notesBox = document.createElement('div');
    notesBox.id = 'extraction-notes-box';
    notesBox.className = 'mt-3 p-3 rounded-xl bg-amber-950/40 border border-amber-800/50 text-xs text-amber-200 space-y-1 hidden';
    document.getElementById('diag-rationale').parentElement.appendChild(notesBox);
  }
  const relevantNotes = notes.filter((n) => !n.startsWith('Extracción ejecutada por parser'));
  if (relevantNotes.length > 0) {
    notesBox.innerHTML = relevantNotes.map((n) => `<p>• ${escapeHtml(n)}</p>`).join('');
    notesBox.classList.remove('hidden');
  } else {
    notesBox.classList.add('hidden');
  }
  document.getElementById('generation-mode-badge').textContent =
    data.negotiation.generation_mode === 'llm_structured'
      ? 'Redacción: Gemini IA (auditado)'
      : 'Modo: Plantilla determinista';

  // Escenarios A vs B vs C
  const sim = data.simulation;
  const scenarios = [
    {
      id: 'A',
      title: 'Escenario A · Actual',
      subtitle: 'Mantener deuda sin cambios',
      metrics: sim.scenario_a,
      comp: null,
    },
    {
      id: 'B',
      title: 'Escenario B · Bajar cuota',
      subtitle: 'Mismo plazo, menor cuota mensual',
      metrics: sim.scenario_b,
      comp: sim.comparison_b_vs_a,
    },
    {
      id: 'C',
      title: 'Escenario C · Bajar plazo',
      subtitle: 'Misma cuota, terminas antes',
      metrics: sim.scenario_c,
      comp: sim.comparison_c_vs_a,
    },
  ];

  const grid = document.getElementById('scenarios-grid');
  grid.innerHTML = scenarios
    .map((sc) => {
      const isRec = sim.recommended_scenario === sc.id;
      const borderClass = isRec
        ? 'border-brand-500 ring-1 ring-brand-500/40 bg-emerald-950/25'
        : 'border-slate-800 bg-slate-900/80';

      if (!sc.metrics.viable) {
        return `
          <div class="print-avoid-break rounded-2xl border ${borderClass} p-4 flex flex-col justify-between">
            <div>
              <h4 class="text-sm font-bold text-white">${escapeHtml(sc.title)}</h4>
              <p class="text-[11px] text-slate-400">${escapeHtml(sc.subtitle)}</p>
              <p class="mt-3 text-xs text-rose-300">${escapeHtml(sc.metrics.inviability_reason || 'Escenario no viable.')}</p>
            </div>
          </div>`;
      }

      const compHtml = sc.comp
        ? `
          <div class="mt-3 pt-3 border-t border-slate-800 space-y-1 text-xs">
            <div class="flex justify-between">
              <span class="text-slate-400">Ahorro neto:</span>
              <span class="font-bold ${sc.comp.net_savings_cop > 0 ? 'text-brand-500' : 'text-rose-400'}">${formatCOP(sc.comp.net_savings_cop)}</span>
            </div>
            <div class="flex justify-between">
              <span class="text-slate-400">VPN ahorro:</span>
              <span class="text-slate-200">${formatCOP(sc.comp.npv_savings_cop)}</span>
            </div>
            ${
              sc.id === 'B'
                ? `<div class="flex justify-between"><span class="text-slate-400">Alivio cuota/mes:</span><span class="text-slate-200">${formatCOP(sc.comp.monthly_payment_reduction_cop)}</span></div>`
                : `<div class="flex justify-between"><span class="text-slate-400">Meses ahorrados:</span><span class="text-slate-200">${sc.comp.months_saved} meses</span></div>`
            }
          </div>`
        : `<div class="mt-3 pt-3 border-t border-slate-800 text-[11px] text-slate-400">Línea base actual de comparación.</div>`;

      return `
        <div class="print-avoid-break rounded-2xl border ${borderClass} p-4 flex flex-col justify-between">
          <div>
            <div class="flex items-center justify-between gap-2">
              <h4 class="text-sm font-bold text-white">${escapeHtml(sc.title)}</h4>
              ${isRec ? '<span class="text-[10px] font-bold uppercase px-2 py-0.5 rounded-full bg-brand-600 text-white">Recomendado</span>' : ''}
            </div>
            <p class="text-[11px] text-slate-400 mt-0.5">${escapeHtml(sc.subtitle)}</p>

            <div class="mt-4 space-y-1.5 text-xs">
              <div class="flex justify-between">
                <span class="text-slate-400">Tasa E.A.:</span>
                <span class="font-semibold text-white">${formatPct(sc.metrics.rate_ea_pct)}</span>
              </div>
              <div class="flex justify-between">
                <span class="text-slate-400">Cuota mensual:</span>
                <span class="font-semibold text-white">${formatCOP(sc.metrics.monthly_total_payment_cop)}</span>
              </div>
              <div class="flex justify-between">
                <span class="text-slate-400">Plazo:</span>
                <span class="text-slate-200">${sc.metrics.term_months} meses</span>
              </div>
              <div class="flex justify-between">
                <span class="text-slate-400">Intereses totales:</span>
                <span class="text-slate-200">${formatCOP(sc.metrics.total_interest_cop)}</span>
              </div>
            </div>
          </div>
          ${compHtml}
        </div>`;
    })
    .join('');

  // Tabla Top Entidades SFC
  const mkt = data.market_rates;
  const avgTxt = mkt.market_summary
    ? `Promedio ponderado mercado: ${formatPct(mkt.market_summary.market_weighted_avg_ea_pct)} E.A.`
    : '';
  document.getElementById('market-subtitle').textContent =
    `${mkt.descripcion_segmento} · Corte ${mkt.fecha_corte} · ${avgTxt}`;

  const tbody = document.getElementById('market-table-body');
  tbody.innerHTML = (mkt.top_entities || [])
    .map(
      (e) => `
      <tr class="hover:bg-slate-800/40">
        <td class="py-2.5 pr-3 text-slate-400 font-semibold">#${e.rank}</td>
        <td class="py-2.5 pr-3 text-white font-medium">${escapeHtml(e.nombre_entidad)}</td>
        <td class="py-2.5 pr-3 text-right font-bold text-brand-500">${formatPct(e.tasa_efectiva_promedio_pct)}</td>
        <td class="py-2.5 pr-3 text-right text-slate-300">${formatPct(e.tasa_mensual_vencida_pct)}</td>
        <td class="py-2.5 text-right text-slate-400">${Number(e.numero_creditos).toLocaleString('es-CO')}</td>
      </tr>`
    )
    .join('');

  // Checklist de costos ocultos
  const checklistEl = document.getElementById('checklist-container');
  const sevStyle = {
    alta: 'bg-rose-950/70 text-rose-300 border-rose-800',
    media: 'bg-amber-950/70 text-amber-300 border-amber-800',
    informativa: 'bg-sky-950/70 text-sky-300 border-sky-800',
  };
  checklistEl.innerHTML = (data.negotiation.hidden_cost_checklist || [])
    .map(
      (a) => `
      <div class="print-avoid-break rounded-xl bg-slate-950/80 border border-slate-800 p-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h4 class="text-xs sm:text-sm font-semibold text-white">${escapeHtml(a.title)}</h4>
          <span class="text-[10px] uppercase font-bold px-2 py-0.5 rounded-full border ${sevStyle[a.severity] || sevStyle.informativa}">
            Prioridad ${escapeHtml(a.severity)}
          </span>
        </div>
        <p class="text-xs text-slate-300 mt-1.5 leading-relaxed">${escapeHtml(a.explanation)}</p>
        <p class="text-xs text-brand-500 mt-2"><strong>Pregúntale al banco:</strong> ${escapeHtml(a.question_for_bank)}</p>
      </div>`
    )
    .join('');

  // Carta Ley 1328
  document.getElementById('letter-body').textContent = stripMarkdownBold(data.negotiation.retention_letter.body_markdown);

  // Descargo oficial
  document.getElementById('official-disclaimer').textContent = data.negotiation.official_disclaimer;
}

// ---------------------------------------------------------------------------
// Exportación nativa de Tarjeta Compartible en PNG (Canvas HTML5 1200x675)
// ---------------------------------------------------------------------------

function downloadShareableCardPng() {
  if (!latestResult) return;
  const card = latestResult.negotiation.shareable_card;
  const canvas = document.createElement('canvas');
  canvas.width = 1200;
  canvas.height = 675;
  const ctx = canvas.getContext('2d');

  // Fondo degradado oscuro FinTech
  const grad = ctx.createLinearGradient(0, 0, 1200, 675);
  grad.addColorStop(0, '#020617');
  grad.addColorStop(0.6, '#0f172a');
  grad.addColorStop(1, '#064e3b');
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, 1200, 675);

  // Borde sutil
  ctx.strokeStyle = 'rgba(16, 185, 129, 0.45)';
  ctx.lineWidth = 4;
  ctx.strokeRect(24, 24, 1152, 627);

  // Encabezado
  ctx.fillStyle = '#10b981';
  ctx.font = 'bold 22px system-ui, -apple-system, sans-serif';
  ctx.fillText('RADAR DE COMPRA DE CARTERA COLOMBIA · DATOS OFICIALES SFC', 64, 86);

  ctx.fillStyle = '#94a3b8';
  ctx.font = '18px system-ui, -apple-system, sans-serif';
  ctx.fillText(`Corte oficial SFC: ${card.fecha_corte_sfc}`, 920, 86);

  // Titular principal
  ctx.fillStyle = '#ffffff';
  ctx.font = 'bold 46px system-ui, -apple-system, sans-serif';
  ctx.fillText(card.headline, 64, 175, 1072);

  // Subtítulo
  ctx.fillStyle = '#cbd5e1';
  ctx.font = '24px system-ui, -apple-system, sans-serif';
  ctx.fillText(
    `${card.credit_category_label} · Referente: ${card.target_entity} (${Math.round(card.rate_spread_bps)} pbs)`,
    64,
    225,
    1072
  );

  // 4 Cajas de métricas
  const boxes = [
    { label: 'TU TASA ACTUAL', value: `${formatPct(card.current_rate_ea_pct)} E.A.`, color: '#fb7185' },
    { label: 'REFERENTE SFC', value: `${formatPct(card.target_rate_ea_pct)} E.A.`, color: '#10b981' },
    { label: 'ALIVIO CUOTA (ESC. B)', value: card.monthly_payment_reduction_cop > 0 ? `${formatCOP(card.monthly_payment_reduction_cop)}/mes` : 'Sin alivio', color: '#ffffff' },
    { label: 'PLAZO AHORRADO (ESC. C)', value: card.months_saved > 0 ? `${card.months_saved} meses` : '0 meses', color: '#ffffff' },
  ];

  boxes.forEach((box, i) => {
    const x = 64 + i * 274;
    const y = 285;
    ctx.fillStyle = 'rgba(2, 6, 23, 0.78)';
    ctx.fillRect(x, y, 254, 155);
    ctx.strokeStyle = 'rgba(148, 163, 184, 0.25)';
    ctx.lineWidth = 2;
    ctx.strokeRect(x, y, 254, 155);

    ctx.fillStyle = '#94a3b8';
    ctx.font = 'bold 15px system-ui, -apple-system, sans-serif';
    ctx.fillText(box.label, x + 20, y + 42);

    ctx.fillStyle = box.color;
    ctx.font = 'bold 30px system-ui, -apple-system, sans-serif';
    ctx.fillText(box.value, x + 20, y + 105, 214);
  });

  // Ahorro VPN y recomendación
  ctx.fillStyle = '#d1fae5';
  ctx.font = 'bold 24px system-ui, -apple-system, sans-serif';
  ctx.fillText(
    card.recommended_scenario === 'A' ? `Escenario recomendado: A (Mantener tasa actual)   ·   Spread vs mercado: ${Math.round(card.rate_spread_bps)} pbs` : `Escenario recomendado: ${card.recommended_scenario}   ·   VPN del ahorro: ${formatCOP(card.npv_savings_cop)}`,
    64,
    515
  );

  // Descargo legal
  ctx.fillStyle = '#94a3b8';
  ctx.font = '16px system-ui, -apple-system, sans-serif';
  ctx.fillText(card.disclaimer_short, 64, 595, 1072);
  ctx.fillText('Proyecto Open-Source · Motor financiero determinista (Python) · Ley 1328 de 2009', 64, 622);

  const link = document.createElement('a');
  link.download = `radar-ahorro-sfc-${card.fecha_corte_sfc}.png`;
  link.href = canvas.toDataURL('image/png');
  link.click();
}

// ---------------------------------------------------------------------------
// Listeners de formularios y acciones rápidas
// ---------------------------------------------------------------------------

function setupActions() {
  // Botón rápido desde el estado vacío
  const emptyDemoBtn = document.getElementById('btn-empty-demo');
  if (emptyDemoBtn) {
    emptyDemoBtn.addEventListener('click', () => {
      document.querySelector('.tab-btn[data-tab="manual"]')?.click();
      document.getElementById('btn-load-demo')?.click();
      document.getElementById('manual-form')?.requestSubmit();
    });
  }

  // Demo manual
  document.getElementById('btn-load-demo').addEventListener('click', () => {
    document.getElementById('credit_category').value = 'libre_inversion';
    document.getElementById('balance_cop').value = '30.000.000';
    document.getElementById('remaining_months').value = '48';
    document.getElementById('current_rate_pct').value = '25.5';
    document.getElementById('rate_input_basis').value = 'EA';
    document.getElementById('current_entity').value = 'Bancolombia';
    document.getElementById('monthly_insurance_current_cop').value = '35.000';
    document.getElementById('monthly_insurance_target_cop').value = '35.000';
  });

  // Demo extracto
  document.getElementById('btn-load-statement-demo').addEventListener('click', () => {
    document.getElementById('raw_statement_text').value =
      `BANCOLOMBIA S.A. - EXTRACTO DE CRÉDITO DE LIBRE INVERSIÓN\n` +
      `Titular: Juan Carlos Pérez Gómez\n` +
      `C.C. 1.144.888.999\n` +
      `Correo: juan.perez@ejemplo.co\n` +
      `Obligación No. 778899001122\n` +
      `Saldo de capital: $30.000.000\n` +
      `Tasa de interés: 25.5% E.A.\n` +
      `Plazo restante: 48 cuotas\n` +
      `Seguro de vida deudores: $35.000`;
  });

  // Submit Manual
  document.getElementById('manual-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    hideError();
    showLoading(true);
    try {
      const overrideRaw = document.getElementById('target_rate_ea_pct_override').value.trim();
      const payload = {
        credit_category: document.getElementById('credit_category').value,
        balance_cop: parseCopInput(document.getElementById('balance_cop').value),
        current_rate_pct: Number(document.getElementById('current_rate_pct').value),
        rate_input_basis: document.getElementById('rate_input_basis').value,
        remaining_months: Number(document.getElementById('remaining_months').value),
        current_entity: document.getElementById('current_entity').value.trim() || null,
        transfer_costs_cop: parseCopInput(document.getElementById('transfer_costs_cop').value),
        monthly_insurance_current_cop: parseCopInput(document.getElementById('monthly_insurance_current_cop').value),
        monthly_insurance_target_cop: parseCopInput(document.getElementById('monthly_insurance_target_cop').value),
        only_fixed_rate: document.getElementById('only_fixed_rate').checked,
        target_rate_ea_pct_override: overrideRaw ? Number(overrideRaw) : null,
        use_llm: true,
      };
      const res = await fetch('/api/analyze/manual', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Error al simular el crédito.');
      renderResults(data);
    } catch (err) {
      showError(err.message);
    } finally {
      showLoading(false);
    }
  });

  // Submit Extracto pegado
  document.getElementById('statement-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    hideError();
    showLoading(true);
    try {
      const text = document.getElementById('raw_statement_text').value.trim();
      const res = await fetch('/api/analyze/statement', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ raw_statement_text: text, use_llm: true }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'No se pudo procesar el extracto.');
      renderResults(data);
    } catch (err) {
      showError(err.message);
    } finally {
      showLoading(false);
    }
  });

  // Submit PDF
  document.getElementById('pdf-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    hideError();
    const input = document.getElementById('pdf_file');
    if (!input.files || !input.files[0]) {
      showError('Selecciona un archivo PDF primero.');
      return;
    }
    showLoading(true);
    try {
      const formData = new FormData();
      formData.append('file', input.files[0]);
      formData.append('use_llm', 'true');
      const res = await fetch('/api/analyze/pdf', { method: 'POST', body: formData });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'No se pudo procesar el PDF.');
      renderResults(data);
    } catch (err) {
      showError(err.message);
    } finally {
      showLoading(false);
    }
  });

  // Descargar PNG de la tarjeta
  document.getElementById('btn-download-card').addEventListener('click', downloadShareableCardPng);

  // Copiar carta al portapapeles
  document.getElementById('btn-copy-letter').addEventListener('click', async () => {
    if (!latestResult) return;
    const btn = document.getElementById('btn-copy-letter');
    await navigator.clipboard.writeText(stripMarkdownBold(latestResult.negotiation.retention_letter.body_markdown));
    const original = btn.textContent;
    btn.textContent = '¡Carta copiada!';
    setTimeout(() => {
      btn.textContent = original;
    }, 2000);
  });

  // Descargar carta .txt
  document.getElementById('btn-download-letter').addEventListener('click', () => {
    if (!latestResult) return;
    const blob = new Blob([stripMarkdownBold(latestResult.negotiation.retention_letter.body_markdown)], {
      type: 'text/plain;charset=utf-8',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `carta-retencion-ley-1328-${latestResult.negotiation.fecha_corte_sfc}.txt`;
    a.click();
    URL.revokeObjectURL(url);
  });
}

document.addEventListener('DOMContentLoaded', () => {
  loadHealth();
  loadEntities();
  setupCopInputs();
  setupTabs();
  setupActions();
});