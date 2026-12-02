##### 可执行软件修复题与教师轨迹蒸馏

本页保留可执行任务与教师选择的研究依据。训练来源、资格清单、人民币预算和实际调用顺序以[当前研究计划](verified_recovery.md)为准

##### 原始研究怎样得到训练数据

| 研究 | 题目与轨迹来源 | 已报告结果与适用性 |
| --- | --- | --- |
| SWE-Gym | 2,438 道实际 Python issue 与可执行环境，用 OpenHands 让 GPT-4o 和 Claude 3.5 Sonnet 解题，按环境测试筛出 491 条成功轨迹，平均约 19 轮、19k token | Qwen2.5-Coder 32B 的 SWE-bench Verified 从 7.0% 到 20.6%。说明可执行任务上的成功轨迹蒸馏是有效研究路线 |
| SWE-smith | 在 128 个仓库构造约 50k 可执行任务，用 Claude 3.7 Sonnet 生成 5,016 条专家轨迹，按成功修复筛选 | Qwen2.5-Coder-Instruct 32B 经训练得到 40.2% SWE-bench Verified。规模和任务环境质量都重要 |
| SCoRe | 从原模型实际生成的错误中学习纠错，研究跨轮分布偏差和行为坍缩 | 说明模仿老师自己的成功路径可能无法覆盖学生实际陷入的错误状态。其数学与代码生成收益不能直接换算成本比赛修复率 |

来源分别为 [Training Software Engineering Agents and Verifiers with SWE-Gym](https://arxiv.org/html/2412.21139v2)、[SWE-smith: Scaling Data for Software Engineering Agents](https://arxiv.org/html/2504.21798v2)、[Training Language Models to Self-Correct via Reinforcement Learning](https://arxiv.org/html/2409.12917v2)

SWE-Gym 与 SWE-smith 的核心流程是先产生有实际工具执行的候选轨迹，再由任务的环境测试给出成功标签，以成功轨迹做拒绝采样微调（RFT）。一个教师生成了漂亮的分析或与参考 diff 相同的代码，均不足以定义真实成功。研究中使用的教师、底座、数据规模和 Harness 与本比赛不同，所以只能把它们当作方法依据，Gemma 的收益还需要本地整题配对

##### 教师选择与成本

DeepSeek V4.1 Flash-1017 的作者报告 DeepSWE v1.1 77.0%，此前 V4 Pro 为 62.7%；GLM-5.3-Flash 作者报告 DeepSWE 63.4%。各模型的 Harness 和预算不同，需统一评测普通功能任务。[DeepSeek 更新公告](https://api-docs.deepseek.com/updates/) · [GLM 官方模型卡](https://huggingface.co/zai-org/GLM-5.3-Flash)

| 候选 | 用途 | 每次累计 150k 输入、8k 输出的估算 |
| --- | --- | ---: |
| DeepSeek V4.1 Flash | SFT 轨迹与续跑 | ¥0.364 峰时、¥0.182 空闲 |
| GLM-5.3-Flash | SFT 轨迹与续跑 | ¥0.1424 |
| Qwen3.8-27B | 开放权重的稀疏 OPD | 以实际卡时计 |
| Qwen3.8-Flash-Next | 开放权重的稀疏 OPD | 以实际卡时计 |

价格为无输入缓存估算，失败尝试计入成本。DeepSeek 官方开放平台服务协议第 4.2 条明确允许将合规输入输出用于其他模型训练及蒸馏；具体第三方 API 服务条款与比赛数据许可仍需逐项确认。[DeepSeek 开放平台服务协议](https://cdn.deepseek.com/policies/zh-CN/deepseek-open-platform-terms-of-service.html)。[DeepSeek 定价](https://api-docs.deepseek.com/quick_start/pricing/) · [GLM 定价](https://help.aliyun.com/en/model-studio/glm-5-3-flash-by-zhipu)

##### 数据质量要求

可执行任务需要公开问题、缺陷源码、依赖环境与独立验证器。候选轨迹来源仍可包括 [Open-SWE-Traces](https://huggingface.co/datasets/nvidia/Open-SWE-Traces)，其许可、任务身份与实际修复结果均需逐条复核

完整测试通过和正确的回归行为是正监督样本的必要条件。来源、任务分区及人工审核结果须保留。失败、空补丁和验证器异常分别记账；训练范围限经审核的普通功能缺陷

本页保留教师选择的研究依据与成本估算。实际接口、数据格式、训练计划与验收结果统一维护在[当前研究计划](verified_recovery.md)
