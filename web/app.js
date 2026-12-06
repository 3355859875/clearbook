const state = {
  workspaces: [],
  currentWs: "saas_cn",
  overview: null,
  selectedExcId: null,
  evalReport: null,
};

const CATEGORY_LABELS = {
  drop_order: "掉单 / 孤立收款",
  missing_settlement: "逾期未到账 / 疑似虚增",
  duplicate_settlement: "疑似重复扣款",
  amount_mismatch: "入账金额不符",
  fee_anomaly: "渠道费率超基线",
  unmatched_refund: "渠道单边退款 / 拒付",
  ambiguous_match: "同额撞单歧义拒识",
  in_transit: "期末 T+N 正常在途",
};

const STAGE_LABELS = {
  exact_id: "Stage 1 · 单号精确",
  fuzzy_memo_net: "Stage 2 · 附言与净额",
  subset_n_to_1: "Stage 3A · 批次合单 (N:1)",
  subset_1_to_n: "Stage 3B · 拆单付款 (1:N)",
  refund_chain: "Stage 4 · 退款冲正链",
};

const ACTION_LABELS = {
  backfill_order: "补标订单已付并补发客户权益",
  reverse_unpaid_credit: "冻结/回收未收款账户额度并冲回",
  accept_fee_variance: "确认超额渠道服务费计入财务费用",
  link_manual_match: "调取完整网银回单人工指定唯一归属",
  book_in_transit: "维持应收在途清算款待下期核销",
  escalate_channel_dispute: "发起渠道异常申诉或原路退回多收款",
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    el.style.display = "none";
  }, 3200);
}

async function apiJson(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(err.detail || "请求失败");
  }
  return res.json();
}

async function loadWorkspaces() {
  const data = await apiJson("/api/workspaces");
  state.workspaces = data.workspaces;
  const sel = document.getElementById("workspaceSelect");
  sel.innerHTML = state.workspaces
    .map(
      (w) =>
        `<option value="${esc(w.workspace_id)}" ${
          w.workspace_id === state.currentWs ? "selected" : ""
        }>${esc(w.name)}</option>`
    )
    .join("");
  if (state.workspaces.length && !state.workspaces.some((w) => w.workspace_id === state.currentWs)) {
    state.currentWs = state.workspaces[0].workspace_id;
  }
}

async function loadOverview() {
  const data = await apiJson(`/api/workspaces/${encodeURIComponent(state.currentWs)}/overview`);
  state.overview = data;
  const wsObj = state.workspaces.find((w) => w.workspace_id === state.currentWs);
  document.getElementById("wsHeading").textContent = wsObj ? wsObj.name : state.currentWs;
  document.getElementById("runMeta").textContent = `批次 ${data.run.run_id} · 费率基线 ${(
    data.run.config.fee_rate_bps / 100
  ).toFixed(2)}%${
    data.run.config.fixed_fee_minor ? ` + ${(data.run.config.fixed_fee_minor / 100).toFixed(2)}` : ""
  } · 截止 ${data.run.config.cutoff_at || "最新"}`;
  document.getElementById("btnExportJournal").href = `/api/runs/${encodeURIComponent(
    data.run.run_id
  )}/journal.csv`;

  const actionableExcs = data.exceptions.filter((e) => e.category !== "in_transit");
  const openCount = actionableExcs.filter((e) => e.status !== "approved").length;
  document.getElementById("navExcCount").textContent = openCount;

  if (!state.selectedExcId || !data.exceptions.some((e) => e.exception_id === state.selectedExcId)) {
    state.selectedExcId = (actionableExcs[0] || data.exceptions[0] || {}).exception_id || null;
  }

  renderOverview();
  renderExceptions();
  renderMatches();
  renderJournal();
  renderAudit();
}

function renderOverview() {
  const s = state.overview.run.summary;
  const kpiGrid = document.getElementById("kpiGrid");
  kpiGrid.innerHTML = `
    <div class="kpi-card accent-blue">
      <div class="kpi-label">自动确定性勾稽率</div>
      <div class="kpi-value num">${(s.auto_match_rate * 100).toFixed(1)}%</div>
      <div class="kpi-foot">共生成 ${s.matched_groups_count} 组核销凭证 · 0 误平账</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">业务有效应收原额</div>
      <div class="kpi-value num">${esc(s.order_gross_total_display)}</div>
      <div class="kpi-foot">订单记录 ${s.total_orders_count} 条（含退款 ${esc(s.order_refund_total_display)}）</div>
    </div>
    <div class="kpi-card accent-green">
      <div class="kpi-label">渠道/银行实收净额</div>
      <div class="kpi-value num">${esc(s.settlement_net_total_display)}</div>
      <div class="kpi-foot">已识别渠道服务费 ${esc(s.settlement_fee_total_display)}</div>
    </div>
    <div class="kpi-card accent-orange">
      <div class="kpi-label">待人工裁决高危异常</div>
      <div class="kpi-value num">${
        state.overview.exceptions.filter(
          (e) => (e.severity === "critical" || e.severity === "high") && e.status !== "approved"
        ).length
      } 项</div>
      <div class="kpi-foot">期末正常 T+N 在途 ${esc(s.in_transit_display)}</div>
    </div>
  `;

  document.getElementById("equationFlow").innerHTML = `
    <div class="eq-term"><div class="eq-term-label">有效订单应收</div><div class="eq-term-val">${esc(
      s.order_gross_total_display
    )}</div></div>
    <span class="eq-op">+</span>
    <div class="eq-term"><div class="eq-term-label">已登记退款</div><div class="eq-term-val">${esc(
      s.order_refund_total_display
    )}</div></div>
    <span class="eq-op">−</span>
    <div class="eq-term"><div class="eq-term-label">核销手续费</div><div class="eq-term-val">${esc(
      s.settlement_fee_total_display
    )}</div></div>
    <span class="eq-op">−</span>
    <div class="eq-term"><div class="eq-term-label">期末在途款</div><div class="eq-term-val">${esc(
      s.in_transit_display
    )}</div></div>
    <span class="eq-op">⇄</span>
    <div class="eq-term" style="border-color:var(--ultramarine);"><div class="eq-term-label">渠道实收净额</div><div class="eq-term-val">${esc(
      s.settlement_net_total_display
    )}</div></div>
    <span class="eq-op">Δ</span>
    <div class="eq-term" style="border-color:var(--terracotta); background:var(--terracotta-tint);"><div class="eq-term-label">待核查净差额（由异常表逐笔解释）</div><div class="eq-term-val">${esc(
      s.unexplained_gap_display
    )}</div></div>
  `;

  const sc = s.extra_meta?.stage_counts || {};
  document.getElementById("stageStrip").innerHTML = [
    ["STAGE 1", "单号精确 + 费率校验", sc.exact_id || 0],
    ["STAGE 2", "附言尾号 / 对手方净额", sc.fuzzy_memo_net || 0],
    ["STAGE 3A", "多对一批次合单子集和", sc.subset_n_to_1 || 0],
    ["STAGE 3B", "一对多拆单打款闭合", sc.subset_1_to_n || 0],
    ["STAGE 4", "跨期退款冲正链", sc.refund_chain || 0],
  ]
    .map(
      ([step, name, cnt]) => `
      <div class="stage-item">
        <div class="stage-step">${step}</div>
        <div class="stage-name">${name}</div>
        <div class="stage-count">${cnt} <span style="font-size:12px;font-weight:400;color:var(--ink-muted);">组</span></div>
      </div>`
    )
    .join("");

  const tbody = document.getElementById("overviewExcBody");
  tbody.innerHTML = state.overview.exceptions
    .map(
      (e) => `
      <tr>
        <td><span class="pill pill-${esc(e.severity)}">${esc(e.severity.toUpperCase())}</span></td>
        <td>${esc(CATEGORY_LABELS[e.category] || e.category)}</td>
        <td><strong>${esc(e.title)}</strong></td>
        <td class="text-right num">${esc(e.exposure_display)}</td>
        <td><span class="pill pill-${esc(e.status)}">${esc(e.status)}</span></td>
        <td><button class="btn" onclick="jumpToException('${esc(e.exception_id)}')">核查凭证</button></td>
      </tr>`
    )
    .join("");
}

window.jumpToException = function (excId) {
  state.selectedExcId = excId;
  switchTab("exceptions");
  renderExceptions();
};

function renderVoucherCard(rec, badgeText) {
  return `
    <div class="voucher-box">
      <div class="voucher-header">
        <span>${esc(badgeText)} · ${esc(rec.source_type)}</span>
        <span class="num">${esc(rec.record_id)}</span>
      </div>
      <div class="kv-row"><span class="kv-key">外部单号/流水号</span><span class="kv-val">${esc(rec.external_id)}</span></div>
      <div class="kv-row"><span class="kv-key">关联参考单号</span><span class="kv-val">${esc(rec.reference_id || "—")}</span></div>
      <div class="kv-row"><span class="kv-key">状态 / 类型</span><span class="kv-val">${esc(rec.status)} / ${esc(rec.record_kind)}</span></div>
      <div class="kv-row"><span class="kv-key">原额 / 手续费 / 净额</span><span class="kv-val">${esc(rec.gross_display)} / ${esc(rec.fee_display)} / <strong>${esc(rec.net_display)}</strong></span></div>
      <div class="kv-row"><span class="kv-key">发生时间</span><span class="kv-val">${esc(rec.occurred_at)}</span></div>
      <div class="kv-row"><span class="kv-key">对手方 / 客户</span><span class="kv-val">${esc(rec.counterparty || "—")}</span></div>
      <div class="kv-row"><span class="kv-key">摘要备注</span><span class="kv-val">${esc(rec.memo || "—")}</span></div>
    </div>
  `;
}

function renderExceptions() {
  const listEl = document.getElementById("excListPane");
  const detailEl = document.getElementById("excDetailPane");
  const excs = state.overview.exceptions;

  listEl.innerHTML = excs
    .map(
      (e) => `
      <div class="exc-item ${e.exception_id === state.selectedExcId ? "selected" : ""}" onclick="selectExc('${esc(
        e.exception_id
      )}')">
        <div class="exc-item-top">
          <span class="pill pill-${esc(e.severity)}">${esc(e.severity.toUpperCase())}</span>
          <span class="num" style="font-weight:700;">${esc(e.exposure_display)}</span>
        </div>
        <div style="font-weight:600; font-size:13.5px; margin-bottom:4px;">${esc(e.title)}</div>
        <div style="display:flex; justify-content:space-between; font-size:12px; color:var(--ink-muted);">
          <span>${esc(CATEGORY_LABELS[e.category] || e.category)}</span>
          <span class="pill pill-${esc(e.status)}">${esc(e.status)}</span>
        </div>
      </div>`
    )
    .join("");

  const cur = excs.find((e) => e.exception_id === state.selectedExcId);
  if (!cur) return;

  const vouchersHtml = [
    ...cur.primary_records.map((r) => renderVoucherCard(r, r.side === "order" ? "主凭证 · 业务订单" : "主凭证 · 渠道/银行流水")),
    ...cur.candidate_records.map((r) => renderVoucherCard(r, "关联合同/候选对比凭证")),
  ].join("");

  const prop = cur.proposals && cur.proposals[0];
  let propHtml = `<div class="guardrail-note">期末正常在途资金无需人工干预，已自动计入『1123 应收在途清算款』。</div>`;
  if (prop) {
    const reviewedBanner =
      prop.review_status !== "pending"
        ? `<div class="guardrail-note" style="border-left-color:var(--verdigris);">
             已由 <strong>${esc(prop.reviewed_by)}</strong> 于 ${esc(prop.reviewed_at)} 裁决为
             <strong>${esc(prop.review_status.toUpperCase())}</strong>${
               prop.review_note ? ` · 备注：${esc(prop.review_note)}` : ""
             }
           </div>`
        : "";
    propHtml = `
      <div class="proposal-card">
        <div class="proposal-banner">
          <div>
            <strong>受控调查器处置提案</strong>
            <span style="font-size:12px; color:var(--ink-secondary); margin-left:8px;">
              来源: ${esc(prop.author_kind)} (${esc(prop.author_name)}) · 置信度 ${(prop.confidence * 100).toFixed(0)}%
            </span>
          </div>
          <span class="pill pill-${esc(prop.review_status === "pending" ? "proposed" : prop.review_status)}">
            ${esc(prop.review_status.toUpperCase())}
          </span>
        </div>
        <div style="font-size:13px; margin-bottom:8px;">
          <strong>根因判定：</strong><span class="num">${esc(prop.root_cause)}</span> &nbsp;|&nbsp;
          <strong>建议动作：</strong>${esc(ACTION_LABELS[prop.recommended_action] || prop.recommended_action)}
        </div>
        <div style="font-size:13.5px; line-height:1.6; background:#fff; padding:10px 12px; border:1px solid var(--rule);">
          ${esc(prop.rationale)}
        </div>
        <div style="margin-top:8px; font-size:12px; color:var(--ink-secondary);">
          锁定证据 ID：${prop.evidence_record_ids.map((id) => `<code class="num">${esc(id)}</code>`).join(" , ")}
        </div>
        ${reviewedBanner}
        <div class="review-form">
          <input id="reviewerInput" class="input-text" style="width:150px;" value="finance-reviewer" placeholder="审批人标识" />
          <input id="reviewNoteInput" class="input-text" style="flex:1; min-width:180px;" placeholder="填写审批或驳回原因（写入审计链）" />
          <button class="btn btn-approve" onclick="submitReview('${esc(prop.proposal_id)}', 'approved')">批准调账入账</button>
          <button class="btn btn-reject" onclick="submitReview('${esc(prop.proposal_id)}', 'rejected')">驳回重查</button>
        </div>
      </div>
    `;
  }

  detailEl.innerHTML = `
    <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:12px;">
      <div>
        <span class="pill pill-${esc(cur.severity)}">${esc(cur.severity.toUpperCase())}</span>
        <span style="font-size:12.5px; color:var(--ink-muted); margin-left:8px;">${esc(cur.exception_id)} · ${esc(
          CATEGORY_LABELS[cur.category] || cur.category
        )}</span>
        <h3 style="margin:6px 0 6px; font-family:var(--serif); font-size:20px;">${esc(cur.title)}</h3>
      </div>
      <div class="num" style="font-size:20px; font-weight:700; color:var(--crimson);">${esc(cur.exposure_display)}</div>
    </div>
    <p style="margin:4px 0 14px; color:var(--ink-secondary);">${esc(cur.detail)}</p>
    <div class="section-header" style="margin-top:12px;">
      <span style="font-weight:700; font-size:13px;">原始凭证双栏溯源核对</span>
      <span class="section-meta">所有金额按最小整数分位精确核对</span>
    </div>
    <div class="evidence-grid">${vouchersHtml}</div>
    ${propHtml}
  `;
}

window.selectExc = function (excId) {
  state.selectedExcId = excId;
  renderExceptions();
};

window.submitReview = async function (proposalId, decision) {
  const reviewer = document.getElementById("reviewerInput").value.trim();
  const note = document.getElementById("reviewNoteInput").value.trim();
  if (!reviewer) {
    showToast("请填写审批人姓名");
    return;
  }
  try {
    await apiJson(`/api/proposals/${encodeURIComponent(proposalId)}/review`, {
      method: "POST",
      body: JSON.stringify({ decision, reviewer, note }),
    });
    showToast(decision === "approved" ? "已批准提案，复式清算分录与哈希审计链已同步更新" : "已驳回提案并记录审计日志");
    await loadOverview();
  } catch (err) {
    showToast(err.message);
  }
};

function renderMatches() {
  const filterVal = document.getElementById("stageFilter").value;
  const list = state.overview.matches.filter((m) => !filterVal || m.stage === filterVal);
  document.getElementById("matchesBody").innerHTML = list
    .map(
      (m) => `
      <tr>
        <td><span class="pill pill-medium">${esc(STAGE_LABELS[m.stage] || m.stage)}</span></td>
        <td class="num">${m.orders.map((o) => esc(o.external_id)).join("<br/>")}</td>
        <td class="num">${m.settlements.map((s) => esc(s.external_id)).join("<br/>")}</td>
        <td class="text-right num">${esc(m.order_gross_display)}</td>
        <td class="text-right num">${esc(m.settlement_fee_display)}</td>
        <td class="text-right num"><strong>${esc(m.settlement_net_display)}</strong></td>
        <td class="text-right num">${esc(m.diff_display)}</td>
        <td>${esc(m.explanation)}</td>
      </tr>`
    )
    .join("");
}

function renderJournal() {
  const jnl = state.overview.journal;
  const badge = document.getElementById("journalBalanceBadge");
  badge.textContent = jnl.balanced
    ? `借贷平衡校验通过 · 借方合计 ${jnl.total_debit_display} == 贷方合计 ${jnl.total_credit_display}`
    : "借贷不平警告";
  badge.className = `pill ${jnl.balanced ? "pill-approved" : "pill-critical"}`;

  document.getElementById("journalBody").innerHTML = jnl.lines
    .map(
      (l) => `
      <tr>
        <td class="num">${l.line_no}</td>
        <td class="num"><strong>${esc(l.account_code)}</strong></td>
        <td>${esc(l.account_name)}</td>
        <td class="text-right num">${l.debit_minor > 0 ? esc(l.debit_display) : "—"}</td>
        <td class="text-right num">${l.credit_minor > 0 ? esc(l.credit_display) : "—"}</td>
        <td>${esc(l.memo)}</td>
        <td class="num" style="color:var(--ink-muted);">${esc(l.source_ref)}</td>
      </tr>`
    )
    .join("");

  document.getElementById("journalFoot").innerHTML = `
    <tr style="background:var(--paper-subtle); font-weight:700;">
      <td colspan="3">合计 (Total)</td>
      <td class="text-right num">${esc(jnl.total_debit_display)}</td>
      <td class="text-right num">${esc(jnl.total_credit_display)}</td>
      <td colspan="2">${jnl.balanced ? "复式分录借贷完全相等" : "差额异常"}</td>
    </tr>
  `;
}

function renderAudit() {
  const v = state.overview.audit_verification;
  const badge = document.getElementById("auditVerifyBadge");
  badge.textContent = v.valid
    ? `SHA-256 哈希链完整 (${v.checked_count} 条记录 · Head ${v.head_hash.slice(0, 12)}…)`
    : `审计链异常: ${v.reason}`;
  badge.className = `pill ${v.valid ? "pill-approved" : "pill-critical"}`;

  document.getElementById("auditBody").innerHTML = state.overview.audit_logs
    .map(
      (log) => `
      <tr>
        <td class="num">#${log.seq}</td>
        <td class="num">${esc(log.created_at)}</td>
        <td><strong>${esc(log.actor)}</strong></td>
        <td class="num">${esc(log.action)}</td>
        <td class="num">${esc(log.target_type)}:${esc(log.target_id)}</td>
        <td class="num" style="font-size:11.5px; color:var(--ink-secondary);">
          ${esc(log.prev_hash.slice(0, 10))}… → <strong>${esc(log.entry_hash.slice(0, 12))}…</strong>
        </td>
      </tr>`
    )
    .join("");
}

async function loadEvalBenchmark() {
  if (!state.evalReport) {
    state.evalReport = await apiJson("/api/eval/benchmark");
  }
  const rows = [
    ["Baseline A · 传统单号+原额精确匹配 (类 ERP)", state.evalReport.overall.exact_only],
    ["Baseline B · 无拒识贪心模糊匹配 (类朴素脚本/提示词)", state.evalReport.overall.naive_fuzzy],
    ["Clearbook · 四级确定性瀑布流 + 歧义主动拒识", state.evalReport.overall.clearbook],
  ];
  document.getElementById("evalBody").innerHTML = rows
    .map(
      ([label, m], idx) => `
      <tr style="${idx === 2 ? "font-weight:700; background:var(--ultramarine-tint);" : ""}">
        <td>${esc(label)}</td>
        <td class="text-right num">${m.tp}</td>
        <td class="text-right num" style="${m.fp > 0 ? "color:var(--crimson);font-weight:700;" : ""}">${m.fp}</td>
        <td class="text-right num">${m.fn}</td>
        <td class="text-right num">${(m.precision * 100).toFixed(1)}%</td>
        <td class="text-right num">${(m.recall * 100).toFixed(1)}%</td>
        <td class="text-right num">${(m.f1 * 100).toFixed(1)}%</td>
        <td class="text-right num" style="${m.false_match_rate > 0 ? "color:var(--crimson);font-weight:700;" : "color:var(--verdigris);"}">${(
          m.false_match_rate * 100
        ).toFixed(2)}%</td>
      </tr>`
    )
    .join("");
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-pane").forEach((p) => {
    p.style.display = p.id === `tab-${tabName}` ? "block" : "none";
  });
  if (tabName === "eval") {
    loadEvalBenchmark();
  }
}

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

document.getElementById("workspaceSelect").addEventListener("change", async (e) => {
  state.currentWs = e.target.value;
  state.selectedExcId = null;
  await loadOverview();
});

document.getElementById("stageFilter").addEventListener("change", renderMatches);

document.getElementById("btnRerun").addEventListener("click", async () => {
  try {
    await apiJson("/api/reconcile/run", {
      method: "POST",
      body: JSON.stringify({ workspace_id: state.currentWs, auto_triage: true }),
    });
    showToast("已完成四级确定性对账与异常取证");
    await loadOverview();
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById("btnOpenImport").addEventListener("click", () => {
  document.getElementById("importModal").classList.add("open");
});
document.getElementById("btnCloseImport").addEventListener("click", () => {
  document.getElementById("importModal").classList.remove("open");
});
document.getElementById("impFile").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (file) {
    document.getElementById("impCsvText").value = await file.text();
  }
});
document.getElementById("btnSubmitImport").addEventListener("click", async () => {
  const csvText = document.getElementById("impCsvText").value.trim();
  const profile = document.getElementById("impProfile").value;
  if (!csvText) {
    showToast("请先选择或粘贴 CSV 内容");
    return;
  }
  const wsObj = state.workspaces.find((w) => w.workspace_id === state.currentWs);
  const currency = wsObj ? wsObj.currency : "CNY";
  try {
    const imp = await apiJson("/api/import/csv", {
      method: "POST",
      body: JSON.stringify({
        workspace_id: state.currentWs,
        currency,
        profile,
        csv_text: csvText,
      }),
    });
    await apiJson("/api/reconcile/run", {
      method: "POST",
      body: JSON.stringify({ workspace_id: state.currentWs, auto_triage: true }),
    });
    document.getElementById("importModal").classList.remove("open");
    showToast(`已导入 ${imp.imported_count} 条记录 (${imp.profile}) 并重跑对账`);
    await loadOverview();
  } catch (err) {
    showToast(err.message);
  }
});

(async function init() {
  await loadWorkspaces();
  await loadOverview();
})();
