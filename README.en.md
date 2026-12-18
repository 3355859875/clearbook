<div align="center">

# Clearbook (清账)

### Deterministic-first, agent-triaged multi-source payment & payout reconciliation workbench.

Self-hosted reconciliation for e-commerce stores, SaaS products, and API platforms.  
Settle ≥94% of fee-netted payouts, N:1 lump-sum batches, 1:N split wires, and refunds with exact integer-cent math;  
route ambiguous collisions, webhook drop-orders, and chargebacks to guardrailed AI agents for evidence triage before human sign-off.

[简体中文](README.md) · **English**

[![M8ven Score](https://m8ven.ai/badge/mcp/3355859875/clearbook?variant=verified)](https://m8ven.ai/mcp/3355859875/clearbook?s=readme)

![Clearing Overview & Accounting Identity](docs/images/overview.png)

</div>

---

## Why Clearbook?

Online businesses reconciling orders against **Stripe**, **Alipay / WeChat Pay**, and **corporate bank statements** hit **The Net Payout Illusion**:

1. **Compound fees & penny rounding**: Gateways deposit net amounts after percentage + fixed fees (`2.9% + $0.30` or `0.60%` half-up). Naive gross-to-bank matching fails immediately.
2. **N:1 batch payouts & 1:N split wires**: Gateways batch multiple days of orders into one bank transfer (`N:1`), while enterprise buyers split large invoices across multiple wires (`1:N`) with truncated order IDs in memos.
3. **Silent revenue leaks**: Webhook timeouts create **drop-orders** (money collected, order still `pending`), replay bugs create **unsettled fulfillments**, and out-of-band chargebacks deduct dispute penalties.

Existing open-source tools either enforce rigid 1:1 exact ID matching (missing batches, fees, and partial memos) or feed entire spreadsheets into LLMs (causing arithmetic hallucinations and catastrophic **false-positive matches** on same-amount collisions).

Clearbook combines a **4-stage deterministic waterfall** with **explicit ambiguity abstention** and **protocol-level MCP guardrails**:

| Method | True Positives | False Matches (FP) | Missed / Escalated (FN) | Precision | Recall | F1 | False-Match Rate |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline A: Strict 1:1 ID + Gross | 34 | 0 | 19 | 100.0% | 64.1% | 78.2% | 0.00% |
| Baseline B: Greedy Fuzzy Window | 35 | 3 | 18 | 92.1% | 66.0% | 76.9% | **7.89%** |
| **Clearbook: 4-Stage Waterfall + Abstention** | **50** | **0** | **3** | **100.0%** | **94.3%** | **97.1%** | **0.00%** |

> All 3 abstained ground-truth pairs are genuinely unidentifiable same-amount anonymous collisions, cleanly isolated into `ambiguous_match` for human review (`13/13 = 100.0%` exception root-cause classification recall).

---

## Highlights

- **Zero-Float Integer Minor-Unit Math**: Every amount is parsed via `Decimal` into integer minor units (cents / fen). Passing raw `float` raises `TypeError`.
- **Dirty CSV Adapters**: Built-in normalization for standard order exports, API top-up tables, Alipay/WeChat merchant bills (stripping `\t="…"` Excel wrappers and `#` summary lines), Stripe Balance/Payout CSVs, and bank statements.
- **4-Stage Deterministic Waterfall**:
  1. `Stage 1 (exact_id)`: Normalized ID match + webhook `drop_order` detection + fee-rate bps deviation check (`fee_anomaly`).
  2. `Stage 2 (fuzzy_memo_net)`: Memo suffix extraction & unique counterparty net matching within `[T-2h, T+96h]`; **refuses to guess** when ≥2 candidates match (`ambiguous_match`).
  3. `Stage 3 (subset_n_to_1 / subset_1_to_n)`: Explicit `payout_batch_ref` aggregation plus bounded exact Subset-Sum for untagged batch payouts and split payments.
  4. `Stage 4 (refund_chain & cutoff)`: Links refunds/chargebacks and separates normal month-end `in_transit` receivables from overdue `missing_settlement` leaks.
- **Protocol-Isolated MCP Triage (`clearbook mcp`)**:
  - Works 100% offline with deterministic cross-voucher triage; optionally connects external agents via stdio MCP or OpenAI-compatible APIs.
  - **Hard Guardrail**: The MCP server exposes read tools and `propose_resolution` (forcing `pending` status and verifying that every cited `record_id` exists in SQLite), deliberately omitting any approval tool so agents cannot self-approve ledger adjustments.
- **Double-Entry Clearing Journal & SHA-256 Hash-Chained Audit Log**:
  - Exports balanced `Clearing Account (1123)` journal entries (`Total Debits == Total Credits` verified) and maintains a tamper-evident SHA-256 hash chain across imports, runs, proposals, and human sign-offs.

![Side-by-Side Voucher Inspection & Human Approval Gate](docs/images/exceptions.png)

---

## Quick Start

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/3355859875/clearbook.git
cd clearbook

uv sync
uv run clearbook demo               # Seed CNY & USD dirty benchmark workspaces
uv run clearbook serve --port 8420  # Open http://127.0.0.1:8420
```

### CLI & Evaluation

```bash
uv run clearbook eval
uv run clearbook exceptions --workspace saas_cn
uv run clearbook review --proposal prp_xxxx --decision approved --reviewer "finance-lead"
uv run clearbook journal --workspace saas_cn --csv > clearing_journal.csv
uv run clearbook audit --workspace saas_cn
uv run pytest -v
```

### MCP Server Configuration

```json
{
  "mcpServers": {
    "clearbook": {
      "command": "uv",
      "args": ["--directory", "/path/to/clearbook", "run", "clearbook", "mcp"]
    }
  }
}
```

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), [docs/architecture.md](docs/architecture.md), and [ADR 0001](docs/decisions/0001-deterministic-first-and-agent-guardrails.md).

## License

[MIT](LICENSE)
