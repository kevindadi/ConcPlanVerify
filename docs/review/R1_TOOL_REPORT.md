# ConcPlanVerify 第一轮工具修复与审计报告 (`R1_TOOL_REPORT`)

- **工作树基线**：
  - 主仓库 (`main`)：`fc514d55724bd92134182fa7b0599ff6a0e3c3b1`（v8 开发主线，保留原有用户工作树改动与 `.gitignore` 的 `+loop/`）
  - `backends/concir`：`ae975e8c99b333e68189dd5b3f739053e670f265`
  - `backends/unipn`：`448e1525bac87e069581f1831d7c5317b1e7bb10`
  - `backends/spn`：`3045ae08b426e6bf5aaed34abd34b3f612849ef2`
  - 历史实验审计对象 (`0ddc21bba`) 与投稿快照 (`origin/artifact-anonymous` -> `cd1849973`)：仅通过 `git show` / `git ls-tree` 只读核查，未并入 v8。
- **执行模式与禁区遵守**：全流程**严格离线执行**（0 次在线/付费模型 API 调用；未读取、未复制 `.env` 或密钥；未修改 `E:\PaperRepo\papers\ConcPlanVerify`；未修改 `backends/third_party/{lockbud,miri}`；未修改论文章节或定理结论）。
- **一键离线复核命令**（Windows PowerShell 5.1）：
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/verify_r1_offline.ps1
  ```
- **证据目录**：[`docs/review/r1_evidence/`](./r1_evidence/)（含历史审计 JSON/CSV、离线矩阵演示、可重放端到端样例、版本清单、主仓库与子模块完整补丁 `.diff`、卫生检查报告与测试结果清单 `test_results.json`）。

---

## 检查与执行状态总览

| 类别 | 状态说明 | 具体范围 |
| :--- | :--- | :--- |
| **修复前失败复现** | 已实际运行并保留证据 | (1) v1 `PlanBundle.load` 自动补全缺失 `plan_hash` 及 `lowered_cir == scir`；(2) `concir-backend explore` 在 `always_reachable` + `max_states: 3` 截断图上返回 `FAIL`；(3) `concir-backend verify-refinement` 对空 `ImplNet` 返回 `weak_simulation: true, deadlock_free: true, data_guards: true` |
| **修复后通过** | 本地真实 Rust 后端 + Python 离线测试全部通过 | `backends/unipn`、`backends/concir`（workspace unit + integration tests & release 二进制）、`backends/spn`（unit tests & release 二进制）、全量 Python 离线单测（含新增 §1–§5 5 组 R1 回归集）、真实本地后端 E2E 与离线矩阵 dry-run；具体实测计数以 [`r1_evidence/test_results.json`](./r1_evidence/test_results.json) 为准 |
| **显式跳过** | 环境门控，未计作通过 | [`tests/test_live_deepseek_plan.py`](../../tests/test_live_deepseek_plan.py) 中的 6 项在线 DeepSeek 测试（需显式设置 `CONCPLAN_RUN_LIVE_LLM_TESTS=1` 才运行） |
| **环境/工具链适配** | 在报告与版本清单中如实记录 | (1) [`backends/spn/rust-toolchain.toml`](../../backends/spn/rust-toolchain.toml) 原固定本地缺失的 `nightly-2026-10-12`，经最小 `rustc_private` API 适配后切至本地已安装的 `nightly-2026-11-25`（`rustc 1.102.0-nightly (739adecd4 2026-11-24)`）；(2) [`backends/concir/rust-toolchain.toml`](../../backends/concir/rust-toolchain.toml) 原固定缺失的 `nightly-2026-09-04`（仅可选 Miri 动态运行需要），未改动该文件，统一以 `RUSTUP_TOOLCHAIN=stable`（`rustc 1.100.1 (20ddd0171 2026-11-25)`）构建与测试 |
| **未执行** | 遵守本轮授权边界 | 付费在线大模型实验（G0–G3 / 全新对照）、真实自主编码代理（`A9_external_agent` 保持 `not_executed`） |

---

## §0 工作范围、离线卫生与工具链适配

1. **问题**：`tests/test_live_deepseek_plan.py` 直接读取环境尝试发起在线 LLM 请求；`backends/spn` 与 `backends/concir` 的 `rust-toolchain.toml` 分别指向本地未安装的 `nightly-2026-10-12` 与 `nightly-2026-09-04`。
2. **修复**：
   - 在 [`tests/test_live_deepseek_plan.py`](../../tests/test_live_deepseek_plan.py) 中增加 `_require_live_env` 显式门控，仅当 `CONCPLAN_RUN_LIVE_LLM_TESTS == "1"` 时运行；默认离线发现安全跳过全部 6 项 live 测试。
   - 在 `backends/spn` 中适配 5 类机械性的 `rustc_private` API 变更（涉及 `rust-toolchain.toml`、`src/lib.rs`、`src/util/mod.rs` 及 `src/analysis/**` 等 19 个文件），全部改动已导出至 [`r1_evidence/patches/spn.diff`](./r1_evidence/patches/spn.diff)；重新编译测试通过并重建 release 版 `spn.exe`。
   - 保持 [`backends/concir/rust-toolchain.toml`](../../backends/concir/rust-toolchain.toml) 不变，在验证脚本中统一注入 `RUSTUP_TOOLCHAIN=stable` 编译并运行 `cargo test --workspace --offline`（依赖工作区 `.cargo/config.toml` 本地路径补丁 `../unipn`）。
3. **残余限制**：需要 `nightly-2026-09-04` 的可选 Miri 动态种子执行不在离线 Rust 必需测试之列（`concir` 的 Miri-free 模型检验、Petri/解释器差分与 SPN 静态精化均在 `stable` + `nightly-2026-11-25` 上完整运行）。

---

## §1 防止修订时丢失需求，保证已检查设计就是构建输入

### 问题与原始行为
1. Step 2 模型校验失败回退至 Step 1 时，原逻辑允许重写或删减 `goals`、提高或新增运行期/验证期假设，且自动重规划分支可能直接静默 `approve=True`。
2. `Step 2` 对 `unknown` / `unsupported` / `invalid` 结果也可能误入回退或确定性修补；同时 `create_plan` 将 SCIR 确定性修补产物直接覆写或混淆为原始 `scir` 与 `lowered_cir` 同源。
3. `compute_plan_hash` 原先只哈希 `contract` 与 `scir`，未绑定 `intent`、`lowered_cir`、`repaired_cir`、`trace_map` 与 `proof_summary`；`PlanBundle.load` 对缺失 `plan_hash` 自动回填，`build_approved_plan` 准入不足，失败的后续 epoch 还会残留前一 epoch 的 PASS 产物。

### 修复前复现
- 代码路径实测验证：对缺失 `plan_hash` 的旧格式 Bundle 调用 `PlanBundle.load` 会自动补全哈希而不报错；修改实际被构建/提示消费的 `lowered_cir` 或子任务清单后原哈希仍能通过校验。

### 修复措施
1. **需求模型与结构化差异** ([`models.py`](../../src/concplan/planning/models.py), [`diff.py`](../../src/concplan/planning/diff.py))：
   - 为 `GoalItem` 增加 `mandatory` 与 `source_clauses`，为 `AssumptionItem` 增加 `kind` 分类（`environment | design_choice | verification_bound`），为 `IntentContract` 增加 `requirement_mappings`。
   - 新增 [`diff.py`](../../src/concplan/planning/diff.py) (`RequirementDiff` / `diff_intent_contracts`)，检测删减或弱化强制目标（改 `mandatory`、改描述、降级为 `deferred`、`AG EF` 降为 `EF` 等）、收缩范围、变更或强化环境/边界假设、删除需求映射以及删除受保护契约谓词。
2. **回退策略、SCIR/CIR 分离与 Schema v2 规范哈希** ([`workflow.py`](../../src/concplan/planning/workflow.py), [`validator.py`](../../src/concplan/planning/validator.py))：
   - 保留原始 `scir` 与 `lowered_cir` 的边界，把确定性锁修补产出的低层 CIR 独立存放在 `PlanBundle.repaired_cir`（经 `effective_cir()` 优先供给构建，不再伪称为未修改的 `scir`）。
   - Step 2 返回 `unknown` / `unsupported` / `invalid` 时禁止回退 Step 1；Step 1 回退或自动修订若检测到 `preserves_requirements == False`，禁止自动批准，置 `needs_plan_reapproval = True` 并要求人工复核，仅在需求/核心义务不变的纯实现策略调整下允许继续修复。
   - 升级至 Schema v2 (`plan_schema_version = 2`)，`compute_bundle_hash` 规范摘要同时绑定 `plan_schema_version`、`intent`、`contract`、`scir`、`lowered_cir`、`repaired_cir`、`trace_map` 与 `proof_summary`；移除 `PlanBundle.load` 的缺失哈希静默补值，并提供显式的 `migrate_legacy_plan_bundle` 迁移入口（迁移后置未批准，需重验证与再批准）。
   - `approve_plan` / `revise_plan` 明确记录 `approval_source`、`approved_by`、`revisions` 历史；CLI ([`commands.py`](../../src/concplan/cli/commands.py)) 与 MCP ([`handlers_model.py`](../../src/concplan/mcp/handlers_model.py)) 同步返回 `needs_plan_reapproval` 与 `requirement_diff`。
3. **构建准入与按 Epoch 证据隔离** ([`e2e.py`](../../src/concplan/pipeline/e2e.py), [`manifest.py`](../../src/concplan/pipeline/manifest.py))：
   - `build_approved_plan` 严格校验 Schema v2、非空一致性 `plan_hash`、未挂起 `needs_plan_reapproval`、已验证有效 `effective_cir()`、`proof_summary.status == "PASS"` 且 `complete == True`。
   - 每个构建 epoch 初始化独立子目录并清空上一轮 `static_report` / `dynamic_report` / `subtask_reports`，并将各 epoch 历史留存在 `epoch_records` 中，防止后续失败复用前一轮成功证据。

### 证据与残余限制
- **证据**：[`tests/test_r1_requirement_preservation.py`](../../tests/test_r1_requirement_preservation.py) 6 项回归测试（含减员 worker、丢弃联合持锁、降级 `AG EF -> EF`、必需改延期、纯改锁序允许通过、篡改 `lowered_cir`/缺哈希/`complete=false` 拒绝以及重规划后再构建正反例）与 `test_planning_workflow` / `test_e2e_pipeline` / `test_examples_and_cli` 全部通过。
- **残余限制**：`diff_intent_contracts` 对英文/中文自由文本改写的语义等价判断仍基于规范化结构比较（非等价改写默认触发 `needs_plan_reapproval` 保守拦截）；哈希一致性证明“批准备案与实际输入一致”，不能替代人工审查契约本身与自然语言意图的外部对齐。

---

## §2 修正有界验证结论，提供可审计的转换证据

### 问题与原始行为
1. `backends/concir/crates/concir-verify/src/model_check/properties.rs` 中 `Property::AlwaysReachable` (`AG EF`) 在存在截断边界且未到达目标或反向可达失败时可能直接输出 `Outcome::Fail` 而非 `Outcome::Unknown`。
2. 截断图下的 CTL/LTL/health 检查未统一追踪未展开边与 frontier 状态；POR 开关未对 Next / branching-time / fair-LTL 性质保守关闭，也未在报告中同时记录 `por_requested` / `por_effective` / `por_disabled_reason` / `frontier_state_count`。

### 修复前复现
- 修复前使用旧二进制对双步分支模型施加 `always_reachable` + `bounds.max_states = 3` 执行 `explore`，直接输出 `outcome: "FAIL", detail: "goal never reachable"`，将有界探索未到达误判为属性证伪。

### 修复措施
1. **Frontier 追踪与语义修复** ([`graph.rs`](../../backends/concir/crates/concir-engine/src/graph.rs), [`por.rs`](../../backends/concir/crates/concir-engine/src/por.rs), [`properties.rs`](../../backends/concir/crates/concir-verify/src/model_check/properties.rs), [`diagnostics.rs`](../../backends/concir/crates/concir-verify/src/model_check/diagnostics.rs), [`mod.rs`](../../backends/concir/crates/concir-verify/src/model_check/mod.rs))：
   - `StateGraph::frontier_states()` 精确标出 `!processed[s] || had_boundary[s]` 状态；`diagnostics::frontier_reachable_set` 计算可到达任意 frontier 的状态集合。
   - 对 `AlwaysReachable` (`AG EF`)：仅当存在已探索状态 $s$ **既不能到达目标状态集合也不能到达任何 frontier 状态**（即局部闭合死锁/陷井子图可完整证伪）时返回 `Outcome::Fail`；只要前向仍可抵达未展开区域则统一返回 `Outcome::Unknown`。
   - 对 CTL / LTL / liveness health 在截断图上的检查：禁止返回 `PASS`，且凡反例或前向可达路径接触 frontier 状态均降为 `UNKNOWN`；仅当 `complete == true` 且所有强制检查通过才给出总判定 `PASS`。
2. **保守 POR 策略与可审计遥测**：
   - 新增 `por_options_for_contract`：检测 `--no-por`、`X/EX/AX`（next-step）、`ctl` / `always_reachable`（分支时间）、含公平性约束的 LTL 及 `partial_deadlock` / `lost_wakeup` / `wake_starvation` / `acquire_starvation` 健康义务，保守关闭 POR 并上报 `por_requested`、`por_effective`、`por_disabled_reason`、`por_pruned_transitions`、`truncated`、`truncation_reason`、`frontier_state_count`。
   - Python [`triage.py`](../../src/concplan/model_verify/triage.py) 显式区分 `bounded_truncation_unknown`、`unsupported`、`invalid` 与 `FAIL`，禁止将资源界截断归类为契约不可实现或触发需求松弛。
3. **语义文档与差分/时间区分测试** ([`docs/MODEL_VERIFICATION_SEMANTICS.md`](../MODEL_VERIFICATION_SEMANTICS.md), [`differential_and_temporal.rs`](../../backends/concir/crates/concir-verify/tests/differential_and_temporal.rs), [`tests/test_r1_bounded_verification.py`](../../tests/test_r1_bounded_verification.py), [`tests/fixtures/r1_temporal/`](../../tests/fixtures/r1_temporal/))：
   - 移植并验证 `partial_deadlock_bystander` 的 3 个对比版本：`buggy.cir.json`（死锁 + `always_reachable` `FAIL`）、`early_release.cir.json`（`deadlock_free` 与 `always_reachable` `PASS`，但 `holds_all` 联合持锁 `FAIL`）、`fixed.cir.json`（全部 `PASS`）。
   - 验证 `EF p` 为真而 `AG EF p` 为假（`two_step_branch_cycle.json` 中 `flag == 1`）、`AG EF p` 为真而 `AF p` 为假（`loop_escape_ag_ef_vs_af.json` 非公平自旋逃逸）、互斥分支各自可达而合取不可同时达（`EF (flag == 0)`、`EF (flag == 1)` `PASS`，`EF (flag == 0 && flag == 1)` `FAIL`），以及 `Interpreter` vs `Petri` 与 `POR=on` vs `POR=off` 的差分一致性。

### 证据与支持范围表（§2.5）

| 源 SCIR / CIR 语句 (`concir-ir`) | 语义降级目标 (`concir-sem`) | 可观察动作标签 / 效应 | 合成步骤 (`lower` / `Engine`) | 建模假设 | 不支持 / 未知数据 / 边界处理 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `with_locks` / `lock_guard` (`SCIR`) | `MutexLock` .. `MutexUnlock`（含提前返回栈展开清理） | `mutex_lock(res)`, `mutex_unlock(res)` | 结构化控制流与 `TraceMap` SID 映射 | FIFO/顺序一致性、无异常中毒 | 嵌套/静态不可判定锁别名拒收 (`invalid`) |
| `mutex_lock` / `mutex_unlock` | `SemOp::MutexLock` / `MutexUnlock` | `mutex_lock(res)`, `mutex_unlock(res)` | 资源位变迁（占用 / 空闲令牌） | 可重入未建模（重入将自阻） | 未知资源名静态诊断 `E0xx` -> `INVALID` |
| `rwlock_read` / `rwlock_write` / `rwlock_unlock` | `RwLockRead` / `RwLockWrite` / `RwLockUnlock` | `rwlock_read_lock`, `rwlock_write_lock`, `rwlock_*_unlock` | 读者计数器 + 写者独占位 | 不假设特定 OS 写者优先队列 | 未配对解锁或未知锁 ID 拒收为 `INVALID` |
| `condvar_wait` / `notify` / `notify_all` | `CondvarWait` (Phase 1 释放 / Phase 2 Reacquire) & `CondvarNotify` | `condvar_wait(cv)`, `condvar_notify(cv)`, `condvar_notify_all(cv)` | Wait/Wake 同步边；重新加锁记为内部阶段 | `no_spurious_wakeups: true`（显式上报在报告 `assumptions`） | 若无持有配对互斥锁，静态/运行时报违反或 `INVALID` |
| `semaphore_acquire` / `release` | `SemaphoreAcquire` / `SemaphoreRelease` | `sem_acquire(sem)`, `sem_release(sem)` | 有界计数库所流转 | 计数上界由模型资源声明界定 | 无界负数计数或溢出触发 `boundary_events` -> `UNKNOWN` |
| `channel_send` / `recv` | `ChannelSend` / `ChannelRecv` (有界容量) | `channel_send(ch)`, `channel_recv(ch)` | 满/空阻塞变迁 | 通道容量需有限已知常数 | 无界通道标记为 `unsupported` |
| `atomic_load` / `store` / `cas` | 对应 `SemOp::Atomic*` | `atomic_load/store/cas` | 顺序一致视图（`weak_ordering_hazard` 可检查弱序标记） | 默认 `sequential_consistency: true`（明确列于报告） | 若内存序参数触发弱序风险检查则失败 |
| `spawn` / `join` / `scope` | 线程令牌生成与同步汇合 | `tau`（生命周期投影至 $\tau$ ；完成性由 `preserved_goals` 检查） | 为子线程分配帧与句柄，保证完成 join 后推进 | `max_threads` 受 `contract.bounds` 约束 | 越界 `max_threads` 记为 `boundary_events` -> `UNKNOWN` |
| `write_shared` / `read_shared` / `assign_local` / `branch` | 数据槽位更新与分支转移 | `tau`（本地/非同步槽位可受 POR 约减） | 有界整型 / 布尔求值 | 数据值域需有限（超出整型界转边界/未知） | 无界整数、外部 FFI 调用或解析未支持语法分类为 `Unsupported` 或 `Unknown` |
| `async_call` / `await` / `select` | — | — | — | 不假定支持运行时执行器语义 | `support` / `explore` 明确归类为 `unsupported`（退出码 5），不误判 `PASS` |

### 残余限制
- `differential_and_temporal.rs` 与 `test_r1_bounded_verification.py` 证明了修复后的 `concir-verify` / `concir-engine` 在公共有界小模型集上的引擎一致性和反例区分能力，属于**实现证据而非一般性机械化定理证明**。

---

## §3 修复 Rust 实现侧的证据缺口

### 问题与原始行为
1. 空 `ImplNet`（0 states、0 transitions）提交给 `concir-backend verify-refinement` 时直接返回 `weak_simulation: true, deadlock_free: true, lock_divergence_free: true, preserved_goals: true, data_guards: true`（虚假全绿）。
2. `check_preserved_goals` 按全局 `completed_functions` 并集判断复合谓词 `And`，无法识别互斥分支各自只完成一半，也未实现 `HoldsAll`、`NeverHoldsAll`、精确次数 `FunctionCompletedAtLeast`，且未防止跨模块同名函数误匹配；另外还默认把未运行的 `data_guards` 设为 `true`。
3. 未知同步原语被静默投影为 $\tau$ ；资源短名匹配存在多模块歧义时仍盲目选取其一。
4. Python 侧：`spn_mir.py` 在目标夜间工具链缺失时不显式报错；`o3_data_guard.py` 对复杂表达式与未匹配文本静默 `return True`，对 Anchor 下缺失 `codegen_filled.json` 静默返回 `pass`；`ast_purity.py` 漏检裸指针 `*mut`/`*const`、`Cell`/`RefCell`/`UnsafeCell` 与 `macro_rules!`；`subtask_refiner.py` 在缺失 `cargo` 时返回 `pass` 且将仅过局部检查的子任务标成 `"verified"`；`e2e.py` 在 `run_dynamic_conform=True` 且 `mode == "anchor"` 跳过动态检查时仍直接给出 `"verified"`。

### 修复前复现
- 实测将空 `ImplNet` 传入原 `concir-backend.exe verify-refinement`，返回 `{outcome: "pass", checks: {weak_simulation: true, deadlock_free: true, lock_divergence_free: true, preserved_goals: true, data_guards: true}}`。

### 修复措施
1. **Rust 精化验证内核** ([`mir.rs`](../../backends/concir/crates/concir-verify/src/refinement/mir.rs), [`concir_net.rs`](../../backends/spn/src/report/concir_net.rs))：
   - **结构与映射硬门控**：`validate_impl_net` 对空网、零初始令牌 Petri 网以及悬空 state/place/transition 引用直接返回 `outcome: "invalid", impl_net_valid: false`。抽提 `classify_impl_transition`：合法线程生命周期（`is_thread_lifecycle_op`: `spawn`/`join`/`scope`）投影至 $\tau$ ，其他未识别同步操作触发 `unknown_sync_op`（拒绝静默 $\tau$ 擦除并置整体判定不为 `pass`）；短资源名命中多模块时 `canonicalize_checked` 触发 `ambiguous_resource_mapping`；缺目标资源触发 `missing_resource_mapping`。
   - **诚实三态与 `O3 not_run`**：`RefinementReport` 新增 `check_statuses`（`pass | fail | unknown | not_run`）、`extraction_warnings` 与 `impl_net_valid`；当未提供 `codegen_map` + `project_dir` 时 `check_statuses.data_guards == "not_run"`。
   - **逐状态且基于可达集的需求保持 (`check_preserved_goals`)**：`spn/concir_net.rs` 与 `mir.rs` 为每个状态导出/读取 `completed_functions`（`mir.rs` 同时支持可选 `completed_function_counts`）；仅在可达状态子图上逐状态求值 `And` / `Or` / `Not` / `HoldsAll` / `NeverHoldsAll` / `FunctionCompletedAtLeast`；针对缺失逐状态列表的历史/简化 `ImplNet`，仅对纯正单函数或纯析取 `Reachable` 允许退回全局集合，涉及 `And` / `Not` / `n>1` 计数 / 混合锁与函数 / `Always` 不变量均一律返回 `UNKNOWN`。修复 `completed_entry_matches` 跨模块同名碰撞（禁止 `mod_b::work` 误匹配 `mod_a::work` 或误入 `main::work`）。
2. **Python 静态/流程门控**：
   - [`spn_mir.py`](../../src/concplan/code_verify/spn_mir.py)：调用 `cargo` 前检查目标工具链是否真实安装（缺失返回 `status="error", kind="missing_toolchain"`）；导出后即刻校验 JSON 可解析性与合法性；透传 `check_statuses` / `extraction_warnings` / `impl_net_valid` 并处理 `invalid` 语义退出。
   - [`o3_data_guard.py`](../../src/concplan/code_verify/o3_data_guard.py)：新增三态 `evaluate_o3_guard`（`pass | fail | unknown`），对包含 `unsafe`/`extern`/裸指针/`Cell`/`RefCell`/`UnsafeCell`/宏或非常量/复合算术 rhs 的切片统一报 `unknown`；明确传入但缺失 `codegen_map_path` 或 Anchor 工程缺失映射文件均报 `status="unknown"`。
   - [`ast_purity.py`](../../src/concplan/code_verify/ast_purity.py)：三类洞/Anchor 规则均补齐 `\*\s*(?:const|mut)\b`、`UnsafeCell`/`SyncUnsafeCell`/`Cell`/`RefCell`/`OnceCell`、`transmute`/`from_raw_parts`/`static mut` 及 `macro_rules!` 禁令。
   - [`subtask_refiner.py`](../../src/concplan/pipeline/subtask_refiner.py)：`cargo` 缺失改为 `status="error", kind="missing_cargo"`；子任务局部完成标为 `"intra_task_passed"` 并附带 `"global_o2_o3_verified": False`。
   - [`e2e.py`](../../src/concplan/pipeline/e2e.py), [`manifest.py`](../../src/concplan/pipeline/manifest.py), [`handlers_code.py`](../../src/concplan/mcp/handlers_code.py)：报告与 manifest 显式输出 `verification_scope`、`checks_executed`、`checks_skipped` 与 `dynamic_conformance_status`；当 `run_dynamic_conform=True` 且 `codegen_mode == "anchor"` 跳过动态检查时，明确返回 `status = "verified_static_only"` 与 `dynamic_conformance_status = "not_applicable_anchor"`。

### 证据与残余限制
- **证据**：`concir-verify` 单元测试、`spn report::concir_net::tests`、[`tests/test_r1_code_verify_gaps.py`](../../tests/test_r1_code_verify_gaps.py)（含全部正反边界用例以及真实 `spn.exe` + `concir-backend.exe` 机械模式端到端构建通过用例）、以及全部既有静态/E2E 离线套件（`test_static_verify`、`test_live_spn_concir_e2e`、`test_planning_workflow`、`test_e2e_pipeline`、`test_mcp_server`）。
- **残余限制**：(1) SPN 若从含递归/多实例同函数名且未导出逐状态 `completed_function_counts` 的 Rust 程序提取网，涉及 `FunctionCompletedAtLeast { n > 1 }` 时将被保守判定为 `UNKNOWN`；(2) `O3DataGuardPlugin` 仍属于词法 stripping + 更新极性检验，不包含完整符号 SMT 值等价证明（复杂表达式显式返回 `unknown`）。

---

## §4 重建可复核的离线历史实验统计（仅只读审计 `0ddc21bba`）

### 方法与口径差异澄清
- 实现 [`src/concplan/eval/historical_audit.py`](../../src/concplan/eval/historical_audit.py) 与 CLI [`scripts/audit_historical_results.py`](../../scripts/audit_historical_results.py)，严格通过 `git show` 从 `0ddc21bba` 读取 `PHASE3_RESULTS.json` 与 `ABLATION_DELTAS.json`，从逐条脱敏记录独立重算后与原始 `model_arm` 及 `ABLATION_DELTAS.json` 核对；保留所有唯一键值、非执行状态、预算/传输失败、`unknown_score` 与缺失 token 字段数；所有产物经清理，不含本地路径与原始提示文本。
- 与投稿快照 `origin/artifact-anonymous:scripts/score.py` 的口径差异：
  - 历史 `PHASE3_RESULTS` 的 `RF_delivered_all` 仅统计 `accepted == True` 且 `evaluable == True` 的交付集合 $A$ 除以计划集合 $|J|$（未交付或不可评价交付记 0 贡献）；`RF_delivered_acc = sum(rf_j for j in A) / |A|`，不舍入恒等式 `RF_delivered_all * |J| == RF_delivered_acc * |A|` 与基数约束 $|A| \le \text{delivered} \le |J|$ 在所有 18 个 `(batch, model, arm)` 分组上均通过验证（绝对误差 $\le 2\times 10^{-15}$，与原 `model_arm` 及 `ABLATION_DELTAS.json` 零不一致）。
  - 投稿快照 `scripts/score.py` 则针对**最后生成的候选**（无论方法是否 accept）评分，且当任一已生成但非编译失败候选出现 `coverage is None`（`unknown > 0`）时将 `RF_all` 置 `null` 并单列保守下界 `RF_all_known_lower_bound`。
  - Token 统计只累加已知输入/输出 token，推理 token (`reasoning_tokens_known`) 与缺失次数 (`token_fields_missing`) 均单列，绝不重复计入输出总数。

### 独立审计汇总结果（历史快照，`v28` 与 `v29` 严格分开对比）

| 批次 & 工具版本 (`0ddc21bba`) | 模型 / 策略 | 计划 `|J|` | 已执行 / 外部失败 | 交付 (`accepted`) / 可评 `|A|` | 不可评交付 | `RF_delivered_all` | `RF_delivered_acc` | `RF_last_gen_all` | 输入 / 输出 (含推理) / 缺口 |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `strong-link-v28` (`historical_v28`) | `gpt-6-luna` / `G0_direct` | 24 | 24 / 0 | 23 / 23 | 0 | 0.6475 | 0.6757 | 0.6475 | 6128 / 33860 (25722) / 0 |
| `strong-link-v28` (`historical_v28`) | `gpt-6-luna` / `G1_self_iter` | 24 | 24 / 0 | 24 / 24 | 0 | 0.6859 | 0.6859 | 0.6859 | 22622 / 54819 (45705) / 0 |
| `strong-link-v28` (`historical_v28`) | `gpt-6-luna` / `G2_tools_iter` | 24 | 24 / 0 | 24 / 23 | **1** (`scope_bound_k_workers`) | 0.6680 | 0.6971 | 0.6680 | 11446 / 44177 (33536) / 0 |
| `strong-link-v28` (`historical_v28`) | `gpt-6-luna` / `G3_concir` | 24 | 24 / 0 | 13 / 13 | 0 | 0.4234 | 0.7816 | 0.5897 | 166550 / 93256 (49102) / 0 |
| `strong-link-v28` (`historical_v28`) | `glm-5.3-flash` / `G0_direct` | 24 | 23 / 1 (budget) | 20 / 20 | 0 | 0.3588 | 0.4306 | 0.3588 | 5862 / 23612 (10070) / 9 |
| `strong-link-v28` (`historical_v28`) | `glm-5.3-flash` / `G1_self_iter` | 24 | 22 / 2 (1b, 1t) | 21 / 21 | 0 | 0.3964 | 0.4530 | 0.3964 | 26242 / 47594 (23914) / 21 |
| `strong-link-v28` (`historical_v28`) | `glm-5.3-flash` / `G2_tools_iter` | 24 | 21 / 3 (1b, 2t) | 19 / 18 | **1** (`scope_worker_abba`) | 0.3403 | 0.4538 | 0.3507 | 27925 / 56619 (30559) / 27 |
| `strong-link-v28` (`historical_v28`) | `glm-5.3-flash` / `G3_concir` | 24 | 22 / 2 (transport) | 9 / 9 | 0 | 0.2878 | 0.7675 | 0.3695 | 168615 / 72097 (28385) / 15 |
| `strong-link-v29-online` (`historical_v29_revised_g3`) | `gpt-6-luna` / `G3_concir` | 24 | 24 / 0 | 20 / 20 | 0 | 0.6392 | 0.7670 | 0.7206 | 195660 / 75792 (48294) / 0 |
| `strong-link-v29-online` (`historical_v29_revised_g3`) | `glm-5.3-flash` / `G3_concir` | 24 | 22 / 2 (1b, 1t) | 18 / 18 | 0 | 0.5728 | 0.7637 | 0.6374 | 143069 / 35761 (11906) / 25 |

> **说明**：`v29-online` 中的 `G3_concir` 属于修复提示词与重修门控后的修订版 (`historical_v29_revised_g3`)，不得与 `v28` 中的 `G0–G2` 在未同版本重跑的前提下混为一谈 (`same_version_comparable: false`)。

### 四组消融配对自助法重算结果 (`strong-link-v29-ablation`, `seed=7, iters=20000`)

| 对比组 (`vs full`) | 全体计划任务 (`n=24`) 均值差 | 95% 区间 (含 0?) | 共同可评交集 `n` & 均值差 [CI95] | 核对结论 |
| :--- | ---: | :--- | :--- | :--- |
| `gpt-6-luna` / `without_explore` | -0.0018 | `[-0.1125, 0.1071]` (含 0) | `n=18`, `0.0000 [0.0000, 0.0000]` | 与 `ABLATION_DELTAS.json` 一致；统计不显著 |
| `gpt-6-luna` / `without_goal_gate` | **+0.0714** | `[0.0000, 0.1786]` (含 0) | `n=19`, `0.0000 [0.0000, 0.0000]` | **负结果保留**：取消 `goal_gate` 交付 21 优于 `full` 19 |
| `gpt-6-luna` / `without_diagnostics` | -0.0351 | `[-0.1500, 0.0738]` (含 0) | `n=17`, `0.0000 [0.0000, 0.0000]` | 与 `ABLATION_DELTAS.json` 一致；统计不显著 |
| `glm-5.3-flash` / `without_explore` | -0.0244 | `[-0.1119, 0.0500]` (含 0) | `n=16`, `-0.0179 [-0.0536, 0.0000]` | 共同可评交集内亦呈微弱差异，区间含 0 |
| `glm-5.3-flash` / `without_goal_gate` | **+0.0565** | `[0.0000, 0.1488]` (含 0) | `n=17`, `0.0000 [0.0000, 0.0000]` | **负结果保留**：取消 `goal_gate` 交付 19 优于 `full` 17 |
| `glm-5.3-flash` / `without_diagnostics` | **+0.0426** | `[-0.0786, 0.1696]` (含 0) | `n=16`, `-0.0179 [-0.0536, 0.0000]` | 全部任务受传输失败与未交付影响，总体均值反高但共同交集为负，区间均含 0 |

---

## §5 为公平对比建立可执行的离线实验入口

1. **分离任务目录** ([`src/concplan/eval/benchmark_catalog.py`](../../src/concplan/eval/benchmark_catalog.py))：
   - 严格区分 `v8_examples`（6 个 v8 自由文本示例，[`examples/MANIFEST.json`](../../examples/MANIFEST.json)）与 `historical_24_tasks`（24 个历史任务，只读解析 `0ddc21bba:benchmarks/GENERATION_MANIFEST.json`）；记录来源、家族、层阶复杂度、重叠关系、公开可见性、`contamination_claim: "unknown_cannot_claim_contamination_free"` 与需求转换版本/哈希，明确禁止将 6 个示例冒充 24 任务复现。
2. **生成器隔离的冻结外部评价器** ([`src/concplan/eval/frozen_evaluator.py`](../../src/concplan/eval/frozen_evaluator.py))：
   - 生成器仅接收 `GeneratorTaskInput`（自由文本需求、预算上限与允许的生成期反馈通道），`assert_generator_isolation` 强制拒绝任何包含 `frozen_contract`、`reference_cir`、`ground_truth` 字段或将冻结契约/参考 CIR 内嵌进提示文本的输入。
   - 所有对比组由同一版本化 `FrozenEvaluator` (`concplan-frozen-evaluator/r1`) 驱动真实本地 `concir-backend.exe check` / `explore` 评判，独立拆分 `method_accepted`、`emitted_candidate`、`evaluator_status`、`requirement_coverage` 与 `rf_all_contribution`。
3. **10 组对比矩阵、外部代理导入、公平性校验与聚类自助法** ([`src/concplan/eval/experiment_matrix.py`](../../src/concplan/eval/experiment_matrix.py), [`scripts/run_offline_matrix_demo.py`](../../scripts/run_offline_matrix_demo.py))：
   - 完整枚举 `A0_direct_gen`..`A9_external_agent`（显式记录 `generation_feedback_channels`、共享的 `post_hoc_evaluator_version`、预算、停止、重试与计费规则），并将消融组严格定义为“仅在生成期关闭对应门控或局部定位反馈，事后冻结评价标准恒定不变”。
   - 提供 `ExternalAgentArtifact` 导入接口 (`concir-external-agent-artifact/1`)：缺失真实产物的外部代理一律记录 `status="not_executed"`，并硬拒绝 `is_single_prompt_mock == True` 伪造单次提示充当代理。
   - `validate_matrix_fairness` 拒绝将任务集、评价器版本或工具版本不一致的样本盲目合并；`paired_task_cluster_bootstrap` 先按 `task_id` 对多种子重复试验求平均，再按任务聚类抽样，保证重复实验不被计作独立任务。
   - **离线可运行演示** (`scripts/run_offline_matrix_demo.py`)：使用 `offline_scripted_fixture` 标签与真实 `concir-backend.exe`，验证 `A5_v8_full` `PASS`、`A0_direct_gen` `FAIL`、`A9_external_agent` `not_executed`，产物见 [`r1_evidence/offline_matrix_demo/`](./r1_evidence/offline_matrix_demo/)。

---

## §6 可重放端到端样例与改动文件清单

### 代表性可重放样例证据链 (`r1_evidence/replayable_example/`)

| 环节 | 追踪对象 / 真实输出证据 |
| :--- | :--- |
| 需求条目 | `G1`（无锁死锁）、`G2`（worker `w1` 完成）、`G3`（纯计算序列洞） -> `intent_raw` (`transfer_contract`) |
| 契约谓词 | `p_dl` (`deadlock_free`, req=`G1`)；`p_live` (`ag(implies(main::total >= 0, af(function_completed(main::w1))))`, req=`G2`) |
| 缺陷 SCIR (`scir_buggy.json`) 与降级 CIR (`lowered_cir_buggy.json`) | `w1`: `lock_guard` 顺序 `lock_a -> lock_b` (`s1`, `s2`)；`w2`: 逆序 `lock_b -> lock_a` (`s1`, `s2`) |
| 真实探索反例 (`buggy_explore_report.json`) | `states_explored=57`, `outcome="FAIL"`, `por_effective=false` (`por_disabled_reason="branching_time_ctl_or_ag_ef_property"`)；死锁路径 `main::main::s1 -> main::w1::s1 -> main::w2::s1 -> main::w1::s2 -> main::w2::s2` (`lock_order_deadlock`) |
| 修复后模型 (`repaired_cir.json`, `repaired_explore_report.json`) | 统一为 `lock_a -> lock_b`；`states_explored=47, transitions_explored=68, truncated=false, complete=true, outcome="PASS"` |
| Anchor/Mechanical Rust 与真实现实后端精化 (`rust_skeleton_excerpt.rs`, `refinement_report.json`) | `h_w1="10 + 2"` (`src/main.rs:41-41`), `h_w2="20 + 1"` (`src/main.rs:67-67`)；`AstHolePurityPlugin`, `O3DataGuardPlugin`, `SpnMirRefinementPlugin` (`spn.exe` + `concir-backend.exe`) 全通过，机械动态一致性 `pass` (`verified`, `verification_scope="static_and_dynamic"`) |
| 诚实范围标注 (`traceability_map.json`) | 若在 `verify-refinement` CLI 独立调用中未传 `--project-dir` 则 `check_statuses.data_guards` 明确为 `not_run`；复合 O3 / Anchor 下跳过的动态检查均分别标明 |

### 变更仓库与文件索引

- **完整补丁与新增文件清单**：[`r1_evidence/patches/`](./r1_evidence/patches/)（包含 [`main.diff`](./r1_evidence/patches/main.diff)、[`concir.diff`](./r1_evidence/patches/concir.diff)、[`spn.diff`](./r1_evidence/patches/spn.diff)、[`concir_differential_and_temporal.rs`](./r1_evidence/patches/concir_differential_and_temporal.rs) 及 [`new_files_manifest.json`](./r1_evidence/patches/new_files_manifest.json)）。
- **主仓库 (`main`)**：
  - 修改：`.gitignore`（保留已有 `+loop/`）、`src/concplan/planning/{__init__,models,validator,workflow}.py`、`src/concplan/model_verify/triage.py`、`src/concplan/code_verify/{ast_purity,o3_data_guard,spn_mir}.py`、`src/concplan/pipeline/{e2e,manifest,subtask_refiner}.py`、`src/concplan/cli/commands.py`、`src/concplan/mcp/{handlers_model,handlers_code}.py`、`tests/{test_live_deepseek_plan,test_planning_workflow}.py`。
  - 新增：`src/concplan/planning/diff.py`、`src/concplan/eval/{__init__,historical_audit,benchmark_catalog,frozen_evaluator,experiment_matrix}.py`、`docs/MODEL_VERIFICATION_SEMANTICS.md`、`docs/review/R1_TOOL_REPORT.md`、`docs/review/r1_evidence/*`、`scripts/{audit_historical_results,run_offline_matrix_demo,export_r1_evidence}.py`、`scripts/verify_r1_offline.ps1`、`tests/fixtures/r1_temporal/*`、`tests/test_r1_{requirement_preservation,bounded_verification,code_verify_gaps,historical_audit,offline_experiment_infra}.py`。
- **子模块 `backends/concir` (`ae975e8c`)**：
  - 修改：`crates/concir-engine/src/{graph,por}.rs`、`crates/concir-verify/src/model_check/{diagnostics,properties,mod}.rs`、`crates/concir-verify/src/refinement/mir.rs`。
  - 新增：`crates/concir-verify/tests/differential_and_temporal.rs`。
- **子模块 `backends/spn` (`3045ae08`)**：
  - 修改：`rust-toolchain.toml`、`src/lib.rs`、`src/util/mod.rs`、`src/report/concir_net.rs`、`src/analysis/{callgraph.rs,memory/ownership.rs,memory/pta/**,primitives/{atomic,blocking}.rs,sync/ty.rs}`。
- **子模块 `backends/unipn` (`448e1525`)** 与第三方目录 `backends/third_party/{lockbud,miri}`：**无任何改动**。
