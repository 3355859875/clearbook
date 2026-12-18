<div align="center">

# 清账 Clearbook

### 确定性清算引擎优先、受控 Agent 取证兜底的跨源对账与异常核查工作台

面向电商独立站、SaaS 与 API 服务平台的自托管财务核对工具。  
用整数分位确定性引擎解决 ≥94% 的手续费扣减、批次合单（N:1）、拆单汇款（1:N）与退款核销；  
把剩下的掉单、重复扣款与同额撞单交给受控 Agent 取证，经人工审批后生成借贷必相等的复式清算分录。

**简体中文** · [English](README.en.md)

[![M8ven Score](https://m8ven.ai/badge/mcp/3355859875/clearbook?variant=verified)](https://m8ven.ai/mcp/3355859875/clearbook?s=readme)

![清算总览与平衡恒等式](docs/images/overview.png)

</div>

---

## 为什么做这个项目（真实市场痛点）

电商卖家（Shopify / Stripe）与在线软件 / API 服务商（支付宝 / 微信商户 / 公户转账 / 充值订单库）在日常平账中长期受困于**「净额结算假象（The Net Payout Illusion）」**：

1. **复合扣费与分币尾差**：支付渠道打入银行卡的是扣除百分比 + 固定费（如 `0.60%` 或 `2.9% + $0.30` 四舍五入）后的净额，直接用订单原额连银行流水必然大面积漏配。
2. **多对一批次打款与一对多拆单**：T+1 / T+2 清算将多笔订单扣费后合为一笔银行入账（N:1）；企业客户常因限额把大额账单拆成多笔公户汇款（1:N），且摘要只写残缺单号尾号。
3. **高危资金漏损难以及时发现**：Webhook 超时导致**掉单**（收了钱没发货/没充额度），回调重放或误改库导致**虚增履约**（发了权益但无到账），渠道单边退款/拒付（Chargeback）导致坏账。

现有方案存在明显断层：
- **商业对账 SaaS（A2X、Synder 等）**：月费高昂（$50–$500+），强绑定海外软件，不支持国内账单格式与离线私有化部署。
- **传统开源精确对账器**：只支持严格单号一对一原额匹配，遇到批次净额、拆单与残缺附言即失效。
- **纯大模型对账脚本**：将整表直接喂给 LLM 连线，存在算术幻觉、不可复现，且在同额撞单场景下会产生致命的**误平账（False Positive）**。

`Clearbook` 采用**「四级确定性瀑布流 + 歧义主动拒识 + 协议级受控 Agent 取证」**架构，在内置脏数据基准集上的实测表现如下：

| 对账方案 | 正确勾稽 (TP) | 误平账 (FP) | 漏配/转人工 (FN) | Precision | Recall | F1 | 误平账率 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline A：传统单号+原额精确匹配 | 34 | 0 | 19 | 100.0% | 64.1% | 78.2% | 0.00% |
| Baseline B：无拒识贪心模糊匹配 | 35 | 3 | 18 | 92.1% | 66.0% | 76.9% | **7.89%** |
| **Clearbook：四级瀑布流 + 歧义拒识** | **50** | **0** | **3** | **100.0%** | **94.3%** | **97.1%** | **0.00%** |

> 说明：Clearbook 唯一未自动勾稽的 3 对真值，均为凭证物理信息不足的「同金额双匿名订单撞单」与「等额双子集碰撞」，系统按零误平账原则将其 100% 拦截进 `ambiguous_match` 队列交人工裁决；13 项注入异常根因分类准确率 `13/13 (100.0%)`。

---

## 核心特性

- **全链路整数「分（Minor Units）」核算**：接入层统一通过 `decimal.Decimal` 转换为最小货币整数单位（分 / cent），显式拒绝 `float` 直传，彻底消除浮点尾差。
- **开箱即用的脏账单清洗适配器**：内置标准订单表、API 充值表、支付宝/微信商户结算单（自动剥离 `\t="…"` 包裹与首尾注释行）、Stripe Balance/Payout 流水、企业网银公户回单解析。
- **四级确定性匹配引擎**：
  - `Stage 1`：单号精确匹配 + Webhook 掉单拦截 + 合同费率偏离检测（`fee_anomaly`）。
  - `Stage 2`：时间窗内附言单号尾部提取 / 对手方净额唯一匹配 + 多候选碰撞主动拒识（`ambiguous_match`）。
  - `Stage 3`：显式批次号聚合、无批次号有界精确子集和求解（`N:1` 批次净额入账）与拆单闭合（`1:N`）。
  - `Stage 4`：跨期退款/拒付关联 + 期末 T+N 正常「在途资金（In-Transit）」与逾期「漏收款（`missing_settlement`）」切分。
- **协议层隔离的 Agent 取证门禁（MCP + CLI + Skill）**：
  - 内置离线确定性取证调查器（无需配置任何外部 API Key 即可运行）；亦支持挂载标准 MCP Server 或配置兼容大模型接口润色根因说明。
  - **安全硬约束**：MCP 服务端只暴露只读查询与 `propose_resolution`（进入 `pending` 待审队列，且强制校验引用的凭证 `record_id` 真实存在），**故意不暴露审批接口**，杜绝 Agent 自审自批修改账本。
- **复式『中转清算科目』分录与 SHA-256 哈希审计链**：
  - 自动生成 `1123 应收在途清算款`、`1002 银行存款`、`6001 主营业务收入`、`6603 渠道手续费`、`2203 挂账待查` 等借贷必相等分录，支持一键导出 CSV。
  - 导入、对账、提案、人工审批全流程写入前后哈希相连的只追加审计表，支持随时执行篡改验链。

![异常凭证双栏溯源与人工审批门禁](docs/images/exceptions.png)

---

## 快速开始

### 本地运行（需 `uv` 与 Python 3.12+）

```bash
git clone https://github.com/3355859875/clearbook.git
cd clearbook

# 1. 安装依赖（仅依赖 FastAPI、Uvicorn、HTTPX，体积轻量）
uv sync

# 2. 初始化两个多渠道脏数据演示工作区并导出标准 CSV 样本
uv run clearbook demo

# 3. 启动 Web 复核工作台（默认监听 http://127.0.0.1:8420）
uv run clearbook serve --port 8420
```

### 常用命令行

```bash
# 运行三基线量化对照评测
uv run clearbook eval

# 导入真实业务 CSV 并执行对账与自动取证
uv run clearbook import --workspace my_shop --file orders.csv --profile orders_csv --currency CNY
uv run clearbook import --workspace my_shop --file alipay_bill.csv --profile auto --currency CNY
uv run clearbook run --workspace my_shop --currency CNY --fee-bps 60

# 查看待处理挂账异常与提案、执行人工审批、导出复式分录、校验哈希审计链
uv run clearbook exceptions --workspace saas_cn
uv run clearbook review --proposal prp_xxxx --decision approved --reviewer "财务复核员" --note "已核实回单"
uv run clearbook journal --workspace saas_cn --csv > clearing_journal.csv
uv run clearbook audit --workspace saas_cn
```

### 接入外部 AI Agent（MCP Server + Skill）

在支持 MCP 的客户端配置中加入 stdio 服务：

```json
{
  "mcpServers": {
    "clearbook": {
      "command": "uv",
      "args": ["--directory", "/path/to/清账", "run", "clearbook", "mcp"]
    }
  }
}
```

配套提示词规范见 [skills/clearbook/SKILL.md](skills/clearbook/SKILL.md)。若希望内置调查器调用外部兼容接口补充说明，仅需设置环境变量 `CLEARBOOK_LLM_API_KEY`（可选 `CLEARBOOK_LLM_BASE_URL`、`CLEARBOOK_LLM_MODEL`），不写入任何配置文件。

### Docker 自托管部署

```bash
docker compose up -d --build
```

---

## 文档与目录结构

- [系统架构与清算科目设计](docs/architecture.md)
- [ADR 0001：为什么采用确定性引擎优先与 Agent 提案权隔离](docs/decisions/0001-deterministic-first-and-agent-guardrails.md)
- `src/clearbook/`：核心模型、CSV 清洗适配器、四级对账引擎、取证调查器、复式分录、哈希审计链、MCP 与 FastAPI 服务
- `web/`：原生 HTML + CSS + JS 复核工作台（无重型前端框架依赖）
- `tests/`：精确金额、脏格式清洗、基准指标、审计防篡改、MCP 越权拦截与分录平衡自动化测试（`uv run pytest`）

## 当前进度

- **v0.1 已完成**：多格式 CSV 清洗导入、四级确定性匹配引擎、8 类异常分类与离线取证、人工审批门禁、复式清算分录导出、SHA-256 哈希审计验链、标准 MCP stdio 服务端、原生 Web 工作台及三基线评测套件（8 项自动化测试全部通过）。
- **20261218 安全修复**：已人工审批的处置提案冻结，Agent 不能再以同 ID 重提覆盖其金额与理由（MCP 与 HTTP API 同时生效）；6 个 MCP 工具补全 `readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint` 标注；自动化测试增至 10 项。已在 [M8ven](https://m8ven.ai/mcp/3355859875/clearbook) 认领并接入其只读 GitHub App，每次推送自动复检。
- **下一步**：接入 PDF 银行回单本地版面抽取器、支持多币种实时汇率区间折算，以及飞书 / 钉钉审批卡片推送。

## 许可证

MIT License，详见 [LICENSE](LICENSE)。
