# ConcPlanVerify 架构改进与工程演进待办清单（TodoList）

本文档系统性梳理当前 **ConcPlanVerify v5**（`UniPN` + 7-crate `ConcIR` + `SPN` + Python `concplan`）在形式化健全性、状态空间可扩展性、Rust 代码生成质量、Agent 闭环智能度以及工程基础设施上的未完善点，并按优先级给出落地改进路线。

---

## P0：形式化健全性闭环与双层精化打通（核心理论短板）

### 1. 补齐 `O3` 数据—控制契约验证（闭合 `SeqHole` `updates_modeled` 信任缺口）
- **现状问题**：在 SCIR/CIR 中，`seq_hole` 声明了 `updates_modeled`（如建模 `ready = true` 或 `count = count + 1`），阶段 2 模型检验器在证明活性、`while_wait` 唤醒条件与不变式时**无条件信任**该抽象更新。但在阶段 4（`AstHolePurityPlugin` + `SpnMirRefinementPlugin`），`O1` 仅检查孔内无并发原语/无界循环，`O2`（`concir-verify/src/refinement/mir.rs`）仅检查同步动作的弱互模拟，**没有任何静态机制验证 LLM 填入的真实 Rust 顺序代码确实满足 `updates_modeled` 后置条件**。一旦孔内顺序逻辑写反状态更新，将导致“模型证明通过 + `O1`/`O2` 通过，但运行时死锁或活性违背”的健全性漏洞。
- **涉及模块**：`backends/concir/crates/concir-ir/src/scir.rs`、`concir-codegen`、`concir-verify/src/refinement/mir.rs`、`src/concplan/code_verify/`
- **改进方案**：
  1. 在 `seq_hole` 上支持显式前置/后置契约（或由 `updates_modeled` 自动派生 `ensures` 断言表达式）。
  2. **轻量级路径**：由 `concir-codegen` 在孔出口自动织入 `debug_assert!` / 测试态契约断言，结合属性测试快速拦截违约。
  3. **形式化路径**：将单个纯函数化的 `SeqHole` 提取为独立验证单元，接入 **Kani / Verus / Creusot** 或基于 MIR 的轻量级 SMT（Z3）符号执行器，静态放电 `O3_data_guard` 证明义务。
- **验收标准**：构造一个 `updates_modeled` 声称 `ready = 1` 但孔内填入 `ready = 0` 的负例，阶段 4 静态检查稳定阻断并定位到具体 `hole_id` 触发 Loop B 修复。

### 2. 打通 Stage 0 自然语言到 `ReqIR`（$N_{\text{req}}$）的自动合成与动画正例验证
- **现状问题**：Rust 后端已具备 `concir-backend check-req` 与 `verify-design`（$N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$），但 Python 侧 `src/concplan/formalize/workflow.py`（`nl_to_clauses` / `clauses_to_contract`）**尚未自动从自然语言/条款合成 `req_ir.json`**。若调用方未手动传入 `--req-ir`，三层精化链会静默退化为两层（仅靠 CTL/LTL 规约 + $N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$）。
- **涉及模块**：`src/concplan/formalize/workflow.py`、`src/concplan/prompts/`、`src/concplan/pipeline/e2e.py`
- **改进方案**：
  1. 新增孤立提示词 `clauses_to_req_ir.md` 与 `Step 0.2b` 工作流，从 `StructuredRequirements` 自动合成角色里程碑流转网 `req_ir.json`。
  2. 借鉴 Event-B Agent 的 **ProB 动画验证（Animation）** 思想，在 `check-req` 中不仅检查无死锁和里程碑可达，还自动生成一组代表性业务场景正例迹（Witness Scenarios）并反译为自然语言供 Stage 0 自检，杜绝过强保护条件导致的“空洞合法需求网”。
  3. 在 `e2e` 默认开启渐进式合成：先冻结通过 `check-req` 的 `ReqIR`，再在阶段 1 将 `ReqIR` 作为结构锚点输入给 SCIR 生成器，强制每次候选经过 `verify-design`。
- **验收标准**：`concplan e2e --from-nl` 在无需手工提供 `req_ir.json` 的情况下，默认产出 `req_ir.json`、`req_check.json` 与 `design_refinement.json` 并写入 `traceability_manifest.json`。

### 3. 增强 `verify-design`（$N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$）的数据—状态粘合关系（Gluing Relation）
- **现状问题**：当前 `backends/concir/crates/concir-verify/src/refinement/design.rs` 的投影弱模拟仅按变迁上的 `milestone: Option<String>` 字符串标签做观测对齐，忽略了 `ReqProgram.state_vars` / 角色实例计数与 `SemProgram` 共享变量之间的状态粘合不变式（Gluing Invariant）。
- **涉及模块**：`backends/concir/crates/concir-ir/src/req_ir.rs`、`concir-verify/src/refinement/design.rs`
- **改进方案**：
  1. 在 `ReqIR` 或精化映射中允许声明抽象状态变量到具体 `SemProgram` 资源/变量的映射谓词（例如抽象 `buffer_len` 对应具体通道队列长度或计数器 `count`）。
  2. 在 `verify-design` 乘积状态探索时同步校核每个匹配里程碑步前后的粘合谓词一致性，并在失配时输出双网分叉反例迹。
- **验收标准**：即使里程碑事件顺序相同，若代码网违背抽象状态守恒关系，`verify-design` 仍能检出精化失败。

---

## P1：Rust 代码生成范式重构与状态空间可扩展性突破

### 4. 重构 `concir-codegen` 为符合 Rust 所有权惯用法的 RAII 负载内聚代码（消除 `SyncVar<UnsafeCell>` 与条件编译语义分裂）
- **现状问题**：
  1. 生成的共享变量依赖运行时模板 `cir_trace::SyncVar<T>`（内部包装 `UnsafeCell<T>` 并 `unsafe impl Sync`），锁（`Mutex<()>`）与被保护数据（`SyncVar<T>`）在 Rust 类型层面分离，放弃了 Rust 编译器最核心的“借用检查器强制防数据竞争”能力。
  2. 为迁就 `spn` MIR 提取，在 `#[cfg(not(feature = "cir_trace"))]` 下结构化锁守卫绑定为 `Default::default()` 假值（见 `emit_stmt.rs`），导致 `spn` 分析的 MIR 与真实运行二进制存在条件编译分支差异。
  3. 非结构化回退路径仍会产出基于 `loop { match pc { ... } }` 的状态机式非惯用 Rust 代码。
- **涉及模块**：`backends/concir/crates/concir-codegen/`、`backends/spn/`
- **改进方案**：
  1. 在 SCIR 资源定义中建立显式锁—数据从属绑定（`Mutex<PayloadStruct>` / `RwLock<PayloadStruct>`），代码生成直接产出标准 `Arc<Mutex<T>>`，`lock_guard` 直接解引用真实 `MutexGuard<'_, T>`。
  2. 升级 `spn` 的 MIR 识别规则以原生识别泛型 `std::sync::Mutex<T>::lock` / `DerefMut` / `Drop`，彻底移除 `cir_trace` 条件编译双轨制与 `UnsafeCell` 包装（仅对模型显式声明的无锁原子变量生成 `Atomic*`）。
  3. 废弃扁平 `pc` 状态机代码生成回退路径，要求所有进入 Stage 3 的模型均通过结构化控制流生成地道 Rust 代码。
- **验收标准**：生成的 Rust 工程实现零 `unsafe`（`#![forbid(unsafe_code)]`），且 `spn` 与 `cargo test` 编译完全同一份源码路径。

### 5. 在 `UniPN` / `concir-engine` 引入偏序约简（Partial-Order Reduction, POR）与限界符号化引擎
- **现状问题**：`concir_engine::graph::explore_system` 与 `unipn::analysis::temporal` 采用全交错显式状态 BFS。虽然 `unipn::hln::symmetry` 对同类线程多重集做了规范化哈希，但当线程实例数 $N \ge 5$、存在多个独立局部变量/只读步或较大整数域时，无关变迁的全排列交错会迅速触及 `max_states`（默认 `200,000`）上限并返回 `unknown`（退出码 3）。
- **涉及模块**：`backends/unipn/src/analysis/`、`backends/concir/crates/concir-engine/src/graph.rs`
- **改进方案**：
  1. **静态独立性分析 + 顽固集/充裕集（Stubborn Sets / Ample Sets）偏序约简**：利用 Petri 网天然的库所邻接局部性（两个变迁前集/后集与读弧不相交且对当前待证公式原子命题不可见时天然可交换），在安全性和无死锁检查中启用顽固集约简，在 `LTL-X`（无 `next` 算子）检查中启用带环条件（Cycle Proviso）的 Ample-Set 约简。
  2. **大整数域抽象/SMT 有界模型检验（BMC）补充**：对宽值域计数器提供区间抽象或可选 Z3 BMC 后端作为显式状态探索被截断（`unknown`）时的降级兜底。
- **验收标准**：在 6~8 线程的生产者—消费者与读写锁基准上，可达探索状态数降低一个数量级以上，原本触发 `unknown` 的用例稳定在秒级内返回精确 `pass`/`fail`。

### 6. 扩展目标并发原语生态（`Atomic Ordering`、`crossbeam`、异步 `tokio::sync`）
- **现状问题**：当前 `SemOp`、`concir-codegen` 与 `spn` 仅覆盖 `std::sync::{Mutex, RwLock, Condvar}`、顺序一致原子操作（假设 SC 内存模型）以及教学用自定义 `Semaphore`/`Channel`，尚不能直接验证真实生产项目广泛使用的 `tokio` 异步任务/锁、`crossbeam::channel` 或 `Acquire`/`Release` 弱内存序同步。
- **涉及模块**：`concir-ir`、`concir-sem`、`concir-codegen`、`concir-engine`、`backends/spn`
- **改进方案**：
  1. 分阶段引入原语适配器（Profile）：第一阶段将生成通道切换至标准 `std::sync::mpsc` / `crossbeam_channel` 并在 `spn` 中补齐识别签名；第二阶段引入异步 `async fn` + `tokio::sync::{Mutex, Notify, Semaphore, mpsc}` 骨架与状态机挂起（`.await` 屈服点）建模。
- **验收标准**：新增至少 2 个基于标准库/主流生态通道与异步 `Notify` 的端到端验证示例。

---

## P2：Agent 验证修复闭环精细化（结合 Event-B Agent 启发）

### 7. Loop A 故障分类路由：前置确定性修复 + 局部差分修订（替代盲目全量重写）
- **现状问题**：当前 `e2e.py` 的 Loop A 与 `WholeArtifactRevisionWorkflow` 在模型检验失败时，直接将原始反例 JSON 喂给 LLM 要求**全量重写整份 SCIR JSON**；已有的 `concir-repair`（确定性锁序交换修复器）未被编排进 `e2e.py` 自动闭环，且历史局部补丁基础设施删除后缺少结构化 AST 级局部修订。全量重写易引发“按下葫芦浮起瓢”（修好死锁却破坏原本已通过的活性或丢失 `req` 标签）。
- **涉及模块**：`src/concplan/pipeline/e2e.py`、`src/concplan/model_verify/`、`backends/concir/crates/concir-repair/`
- **改进方案**：
  1. **故障分类诊断器（Failure Triage Router）**：将 Stage 1/2 失败按根因分类为：① 语法/静态类型错误（`check` 失败）、② ABBA 锁序死锁、③ 条件变量信号丢失/孤儿等待（`OrphanedWaiter` / `SignalStarvation`）、④ 互斥/数据竞争违背、⑤ 活性/空洞蕴含违背。
  2. **确定性修复优先**：遇到 ② 锁序死锁时，在调用 LLM 前先自动运行 `concir-backend repair`；若存在零代价锁序重排解则直接采纳，节省整轮 LLM 调用。
  3. **函数/模块级局部 SCIR 修订**：对多模块/多函数 SCIR，利用 `TraceMap` 和反例涉及的 `function`/`sid` 锁定故障函数，仅让 LLM 修订受影响的函数体并由宿主合并校验未改动模块的不变性。
- **验收标准**：在多模块死锁与信号丢失基准上，Loop A 平均收敛轮次下降，且未受影响模块的 AST 哈希保持不变。

### 8. 反例迹（Counterexample Trace）的自然语言因果摘要器
- **现状问题**：`concir-verify` 输出的反例迹是底层 Petri 网库所标识与扁平 `sid` 变迁序列，直接拼入 Prompt 会消耗大量上下文且增加 LLM 推理负担。
- **涉及模块**：`backends/concir/crates/concir-verify/src/diag.rs`、`src/concplan/core/prompts.py`
- **改进方案**：利用 `TraceMap` 将扁平反例迹自动折叠还原为按线程交错排列的 **SCIR 语句级时序表**（高亮抢锁点、条件失配点、未唤醒阻塞点及各角色的阻塞终态原因），同时输出紧凑因果摘要供 Loop A / Loop C 使用。
- **验收标准**：反例反馈 token 体积缩减 50% 以上，同时包含精确到 SCIR 节点级的多线程交错因果说明。

---

## P3：工程规范化收尾、遗留清理与持续集成

### 9. 清理残余未使用 Prompt/接口资产与 Rust 编译警告清零
- **现状问题**：
  1. 在移除历史实验性 `ExternalPatchRepairWorkflow` 后，`src/concplan/prompts/` 下仍残留未被主流程调用的 `cir_patch.md`、`cir_local_revision.md`，以及 `src/concplan/core/prompts.py`、`providers.py`、`client.py` 中的 `patch_user_prompt`、`PatchCandidateProvider`、`repair_context`/`evaluate_patch` 等半悬空接口。
  2. `backends/concir` 工作区在 `cargo check --tests` 下仍存在约 70 处 `unused import` / `unused assignment` 编译警告。
  3. 仓库各目录存在历史遗留的多版本 `.pyc`（如已删除模块的 `bounded_monitor.cpython-*.pyc`、`patch_repair.cpython-*.pyc`）。
- **涉及模块**：`backends/concir/crates/*`、`src/concplan/core/`、`src/concplan/prompts/`
- **改进方案**：
  1. 在 `backends/concir` Workspace 根 `Cargo.toml` 启用 `[workspace.lints.rust] unused_imports = "deny"` 并一次性清理全部警告。
  2. 对 `cir_local_revision.md` 决定“接入 P2 局部 SCIR 修订闭环”或“与 `cir_patch.md`、`PatchCandidateProvider` 一并彻底移除”，做到零悬空资产。
  3. 清理陈旧 `__pycache__` 产物并补充构建前卫生检查。
- **验收标准**：`cargo clippy --workspace --all-targets -- -D warnings` 零警告通过；Python 包内无任何未被引用且非公开契约的孤立模块/模板。

### 10. 建立跨子模块自动化 CI 与工具链版本锁定矩阵
- **现状问题**：`ConcPlanVerify` 强依赖三个本地 Rust 仓库（`unipn`、`concir`、以及绑定特定 Nightly `rustc_private` ABI 的 `spn`），目前缺少一键构建校验脚本与 GitHub Actions 跨仓回归流水线。
- **涉及模块**：根目录 `.github/workflows/`、`scripts/`、`backends/spn/rust-toolchain.toml`
- **改进方案**：
  1. 编写统一构建与自检脚本（`scripts/bootstrap_and_test.ps1` / `.sh`），自动校验子模块状态、按 `rust-toolchain.toml` 编译 `concir-backend` 与 `spn`、并运行 Rust 3 仓测试 + Python 全量测试。
  2. 配置 CI 流水线缓存 Cargo 与 Nightly 工具链，每次提交自动跑通契约一致性（含 `validate-contract`、`verify-design`、`spn` 实时精化）端到端门禁。
- **验收标准**：新克隆仓库可通过单条命令完成全栈编译与 100% 测试回归验证。
