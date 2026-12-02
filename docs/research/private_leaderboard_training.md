##### 初期私榜微调方案

本页记录 2026-11-25 的初期规划和当时的证据，后续配对结果、教师适配及实际执行参数以[当前研究计划](verified_recovery.md)为准

##### 决策

先评测已有的 48 步 LoRA，再训练一份面向真实失败的短片段 SFT。冻结已评分 0.17 的 31B Harness，用跨仓库题目评估完整修复和时间成本。在线 RL 留给隔离执行、奖励校准和 rollout 成本均过关之后

当前仓库已经验证 MI308X 上的梯度更新与回载，以及 48 GB RTX 4090 上量化推理的 adapter 生效。当时完整 Agent 配对结果仍缺失，0.17 是基线的历史公榜分数。[实测记录](training_handoff.md)

##### 私榜可确认的范围

| 可确认事实 | 对实验的影响 |
| --- | --- |
| 隐藏集约 120 道，约一半进入公榜、一半进入私榜，最终名次由私榜决定 | 训练目标是跨仓库修复。公榜单次波动只能作为弱信号 |
| 隐藏题来自私有仓库，主办方确认与公开训练仓库不重合。语言、领域及难度比例没有公开 | 优先训练能跨项目复用的编辑及纠错能力。Python 占优是首轮的工程取舍 |
| 官方公开 129 题来自 FastAPI、Rich、Requests、HTTPX。官方说明公开题和隐藏题沿用相同的验证标准，独立验证器对应用补丁后的仓库给出通过或失败 | 已接触的公开题只用于诊断和环境回归。外部评测需独立冻结 |
| 全批 Agent 执行上限 12 小时，含环境准备，补丁验证另计 | 若按 120 题顺序执行、每题用满 5 分钟估算，Agent 占 10 小时，其他开销余约 2 小时。8 分钟用满为 16 小时。实际按端到端用时和尾延迟验收 |

读取日期为 2026-11-25，采用官方 Competition Pages 和工作人员答复。当前支持 31B、12B、E4B、E2B，同一提交的所有 Agent 使用同一底座。本轮固定 31B CT，以保持与已有配对基线可比。官方时间表为 2026-12-02 23:59 UTC 截止，规则是一日最多一份、至多两份最终候选。[官方 Data](https://www.kaggle.com/competitions/gemma-4-developer-agent/data) · [仓库不重合说明](https://www.kaggle.com/competitions/gemma-4-developer-agent/discussion/747248#3535945) · [官方 Overview](https://www.kaggle.com/competitions/gemma-4-developer-agent/overview) · [模型公告](https://www.kaggle.com/competitions/gemma-4-developer-agent/discussion/748287) · [规则](https://www.kaggle.com/competitions/gemma-4-developer-agent/rules)

##### 数据选择

| 数据 | 分配 | 理由与使用条件 |
| --- | --- | --- |
| [SWE-Gym](https://huggingface.co/datasets/SWE-Gym/SWE-Gym/tree/bb94ed9e39bbeb96a7fcbfb533b80f25a7fd59cb) | 可验证编辑和初期训练对照 | 2,438 道、11 个 Python 仓库。本项目已有 48 条可复现的局部编辑。同一任务的参考补丁可用于构造编辑目标，轨迹则要另行回放。SWE-Gym 论文在其他底座上观察到训练收益，Gemma 的收益仍待测。[论文](https://arxiv.org/abs/2412.21139) |
| [SWE-rebench-V2](https://huggingface.co/datasets/nebius/SWE-rebench-V2/tree/d7608f017a29ab256400ad4b73d5248d97204966) | 扩大真实 issue 的仓库覆盖 | 约 3.2 万条，含原始提交、测试、镜像标识与仓库许可证。只选许可证清晰、端到端可复验的样本，用它补齐 API 兼容、状态边界和跨模块修复。[论文](https://arxiv.org/abs/2602.23866) |
| [NVIDIA Open-SWE-Traces](https://huggingface.co/datasets/nvidia/Open-SWE-Traces/tree/4fa4c2ae9afc6b397bc50391d43450c79993c138) | 候选轨迹来源 | 优先抽 `v2.0/sweagent` 的具名且输出许可明确的开放权重教师、`resolved=1`、许可证清晰的记录，可按 `instance_id` 和 `hf_dataset_name` 关联可执行任务。原轨迹的工具协议、命令输出和成功标签都需复核。整段教师思考、参考答案、验证测试不进入模型输入。[数据卡](https://huggingface.co/datasets/nvidia/Open-SWE-Traces) |
| [OOD-C](https://www.kaggle.com/datasets/ozgung/g4-oodc) | 冻结外部评测 | 作者打包了 148 个 Python 仓库的 186 道题，其中 53 道经作者报告在两种 Python 版本中复核过评分条件。从这 53 道开始按仓库去重并在我们的执行环境重新校准。整套 OOD-C 的仓库加入训练排除表。[作者报告](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/tools-held-out-tasks-agent-written-weight-edits) |
| [SWE-smith](https://arxiv.org/abs/2504.21798)、[R2E-Gym](https://arxiv.org/abs/2504.07164) | 后续增加可执行训练环境 | 前者以可控合成任务补足某种失败类型，后者覆盖程序构造环境和验证器，可用于基于测试奖励的训练。首轮集中使用真实 issue 和已验证执行器 |

以规范化仓库身份和 fork 关系先切分，再按 PR、base commit、补丁指纹和近重复问题去重。训练排除 OOD-C、旧 Hydra/Pydantic 评测仓库及四个公开比赛仓库。SWE-rebench 同时是轨迹和外部评测的上游，所有来源在同一张排除表中交叉核对。外部公开题能做到本研究独立留出，是否见过于模型预训练未知。SWE-bench Verified、Pro 等被引用作论文测评的题集保留为外部参照。[SWE-bench 论文](https://arxiv.org/abs/2310.06770)

规则允许公开且平等可得的外部数据，也规定了合理可达性和成本。逐条记录数据发布版本、原仓库许可证、教师和输出使用条款，保留 CC BY 4.0 归因和原代码许可。主办方对外部教师的答复以模型条款和比赛许可兼容为条件。首轮优先采用许可链明确的已发布记录，模糊样本排除。[外部数据规则](https://www.kaggle.com/competitions/gemma-4-developer-agent/rules) · [工作人员答复](https://www.kaggle.com/competitions/gemma-4-developer-agent/discussion/742807#3530102) · [第三方闭源教师数据讨论](https://www.kaggle.com/competitions/gemma-4-developer-agent/discussion/759238)

##### 首轮 SFT

- 先锁定 48 道不同训练 issue，每道最多抽取一个监督动作。目标各约 16 条为定位后提交有效编辑、收到可操作失败反馈后修正编辑、已有充分验证证据时提交补丁。实际分配以可回放数量为准。多个仓库覆盖各失败类型，避免大量近重复模板
- 用同一份 issue、源码快照和工具 schema 复现可见上下文。保留有助于判断的读取、搜索和测试输出，只对最后一个原生助手动作计算 loss。用当前 tokenizer 校验角色、转义、思考通道、动作边界与参数。环境噪声、验证测试或参考补丁泄漏、绕过测试、编辑后留下非必要文件、未实现需求的样本排除
- 对每个任务先校准空补丁触发缺陷、参考修复通过新测试、关键回归在两侧通过；再独立评估候选轨迹的最终补丁。检查公开 API 合约、跨文件一致性和回归。训练里的错误恢复只能看到 Agent 原先能看到的测试输出。双对照是起点，边界题再用独立行为检查辨别窄测试误判。[验证器实证审计](https://arxiv.org/abs/2611.30207)
- 当时的 `posttraining/train.py` 仅支持单个 `edit_file` 目标，最长 2,304 token，Nebula 入口最多 48 步。下一轮可扩展原有编码器，使其支持原生工具目标和既有上下文，先用真实模板做 CPU 回放。训练先保持 48 次更新、rank 8、alpha 16 和文本 `q_proj/o_proj`，单张 MI308X。固定随机种子、记录总监督 token 和最长序列。若需加长序列，先用最长输入实际验证显存
- 沿用已经实测的做法，从比赛 CT 解包到冻结 BF16 底座训练 LoRA，再加载到比赛 CT 推理。QAT 是发布权重的量化感知训练形态。当前适配是对解包后 BF16 基座做普通 LoRA，QLoRA 是在量化基座上训练低秩参数的另一条路线。Gemma 4 的 IT 基座已经后训练，并带思考和函数调用协议，本轮只适配有限预算下的修复动作。[Gemma 4 技术报告](https://arxiv.org/html/2607.02770v2#S3) · [Gemma 调优说明](https://gemma.ai/tuning/) · [现有实测](training_handoff.md)

##### 什么时候做偏好优化或 RL

离线偏好对来自同一 issue、相同的可见前缀和预算，chosen 是通过独立复核的修复，rejected 是测试失败、需求遗漏或回归明确的一侧。先用有效轨迹做拒绝采样 SFT。积累足量可归因的同题对照后，再单独比较 DPO；失败轨迹不能直接作为成功模仿目标

在线 RL 的状态为 issue、当前工作区、合法工具历史及预算。模型动作是原生工具调用或提交，环境返回工具结果。最终奖励只给在独立干净副本中通过修复与回归检查的合法补丁；空补丁、超时、篡改验证或修复失败得零。基础设施失败单独记录并排除于梯度计算。真实时钟保留为成本指标，若后续引入效率奖励，只在已通过的补丁间比较。先用 4 次采样检查训练题是否同时产生成功与失败，再决定是否做小批 GRPO；24 题 × 4 次 × 5 分钟，单会话顺序预算上界为 8 小时 Agent 执行，另计 setup、评分和训练。已有 4090 配对执行的隔离依赖仍需验证，在线 RL 不作为这轮的关键路径。[DeepSWE 的训练成本](https://www.together.ai/blog/deepswe) · [同 Harness 的 GRPO 与难度筛选](https://huggingface.co/blog/harness-adapters-at-scale)

##### 实验验收

1. 先在已经校准的旧题上打通 solver、独立评分与结果回执，比较原模型和已有 48 步候选。旧题结果只用于排查链路
2. 从 OOD-C 复核后的题目中，计划冻结 24 道筛选题和 24 道确认题，两组仓库分离，尽量覆盖至少 12 个仓库每组。若复核后的合格题数不足，先补同协议的外部题再锁定；锁定后出现的校准失败完整记入分母并单列。训练只读取自己的分区
3. 量化推理门禁分三条路由。原模型关闭 LoRA，零 adapter 与训练 adapter 同 rank、模块和加载设置。预热后比较权重信号，检查推理吞吐、首工具时间、思考和原生工具调用一致性。修复质量比较固定两臂的 Harness、题、seed、工具、采样和预算。另测关闭 LoRA 与部署候选各自的生产启动、墙钟和尾延迟，以计入真实开销
4. 筛选线沿用净增至少 2 道经审核的完整修复，合计 Agent 时间增长不超过 10%。记录每道题新增与失去、工具参数错误、空补丁、首次编辑、末次有效验证、超时、总用时和 GPU 时。每个 24 题双臂顺序上限约 4 小时 Agent 执行，另计环境准备、测试和加载。筛选是晋级条件，独立确认才用于决定是否作为提交候选
5. 通过初筛后在确认集复测，预先固定 seed，预算允许时用第二个固定 seed 估计同配置漂移。报告按仓库分组的不确定性和 12 小时预算下的完成风险。缺少完整配对结果时使用已有 0.17 包作可复用基线

零权重 LoRA 的有效权重与原模型相同，服务仍开启 LoRA。一位参赛者的单次同预算实验中，原模型解决 57/129，零权重 LoRA 解决 50/129。该结果也可能受到数值路径和运行波动影响，因此本项目在目标环境测量吞吐、时延和完整修复数。[零权重推理对照实测](https://www.kaggle.com/competitions/gemma-4-developer-agent/discussion/760309)

[编辑时机与补丁验证的 LoRA 微调](lora_edit_and_check.md) · [低秩权重编辑的行为回放与跨仓库验证](low_rank_edit_validation.md)
