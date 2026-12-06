---
name: clearbook
description: 使用清账 (Clearbook) CLI 或 MCP 核查跨源财务对账异常、检索原始订单与银行/支付渠道凭证，并提交带证据链的待审批调账提案。
---

# Clearbook Agent Skill

当用户让你调查对账差异、核对掉单/漏收款/重复扣款/批次结算尾差，或为挂账异常撰写处置意见时，严格遵循本流程。

## 安全红线（必须遵守）

1. **禁止心算或浮点估算金额**：所有金额以系统返回的最小整数单位（`gross_minor` / `fee_minor` / `net_minor`）及展示字段为准。
2. **禁止编造证据 ID**：调用 `propose_resolution` 时，`evidence_record_ids` 只能填写从 `inspect_exception` 或 `search_records` 实际查到的 `ord_xxx` / `stl_xxx`。系统会校验存在性并拒绝虚构凭证。
3. **只提交提案，不越权代批**：Agent 的职责是取证并提交 `pending` 状态的 `ResolutionProposal`；最终 `approve / reject` 必须由人类财务或负责人在网页工作台或 `clearbook review` 完成。

## 推荐排查步骤

1. **查看全局清算平衡**：
   - MCP：`get_clearing_summary(workspace_id="saas_cn")`
   - CLI：`uv run clearbook exceptions --workspace saas_cn --json`
2. **逐条深挖高危异常（`critical` / `high`）**：
   - MCP：`inspect_exception(exception_id="exc_...")`
   - 若为孤立收款（`drop_order`）或同额撞单（`ambiguous_match`），调用 `search_records` 搜索相近金额、客户名或单号后缀，寻找未关联线索。
3. **提交结构化处置提案**：
   - MCP：`propose_resolution(...)`，写明根因分类、建议动作（如 `backfill_order`、`reverse_unpaid_credit`、`accept_fee_variance`、`link_manual_match`）、引用的真实凭证 ID 与核查依据。
