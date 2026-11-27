##### 可执行软件修复题与教师轨迹蒸馏

本轮将题目和真实执行轨迹作为后训练的数据资产。已有训练候选 48 道、动作回放候选 24 道和独立确认题 24 道，首批训练候选只有 2/12 通过 CPU 环境校准。当前首先需要补齐可执行训练任务，其次比较教师在同一工具协议下能产生多少真实、可复验的修复。完整教师轨迹用于积累行为范例，优先从 Gemma 实际出现错误的编辑状态提取训练目标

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
| DeepSeek V4.1 Flash | SFT 轨迹与续跑 | $0.0546 峰时、$0.0273 谷时 |
| GLM-5.3-Flash | SFT 轨迹与续跑 | ¥0.1424 |
| Qwen3.8-27B | 开放权重的稀疏 OPD | 以实际卡时计 |
| Qwen3.8-Flash-Next | 开放权重的稀疏 OPD | 以实际卡时计 |

价格为无输入缓存估算，失败尝试计入成本。DeepSeek 官方开放平台服务协议第 4.2 条明确允许将合规输入输出用于其他模型训练及蒸馏；具体第三方 API 服务条款与比赛数据许可仍需逐项确认。[DeepSeek 开放平台服务协议](https://cdn.deepseek.com/policies/zh-CN/deepseek-open-platform-terms-of-service.html)。[DeepSeek 定价](https://api-docs.deepseek.com/quick_start/pricing/) · [GLM 定价](https://help.aliyun.com/en/model-studio/glm-5-3-flash-by-zhipu)

##### 怎样得到高质量题目加 rollout

先复用已经发布的可执行真实 issue。当前 SWE-rebench 候选的困难主要来自为旧 Python 仓库重建依赖。优先核对公开的原版环境资产和既有可用镜像，在相同隔离环境下用原版与参考修复校准，不为获得绿色测试而改写缺陷断言。公开轨迹库如 [Open-SWE-Traces](https://huggingface.co/datasets/nvidia/Open-SWE-Traces) 可作为候选数据来源；其许可、教师信息、关联任务、工作区状态和补丁需要重新校验。对每条已接触轨迹单独登记来源，避免与冻结 24 题交叉。首轮聚焦普通、可局部修复的输入边界、API 兼容、格式化、数据转换及回归行为，排除安全漏洞和攻击复现类任务

每个题目由四类资产组成，分别为任务提述与缺陷源码，经过验收的执行环境与依赖，独立 grader，以及实际模型交互轨迹。合格题的空补丁触发所有预置缺陷断言，参考修复通过缺陷和稳定回归，多独立要求的题用部分修复负例辨别。如果已有测试不足以区分需求，可以在离线 grader 侧补充独立行为检查。模型只能看到用户 issue、缺陷源码与其正常工具返回

教师直接从同一隔离任务环境获得工具观察，使用冻结 Harness 的结构化工具 schema。每次工具结果由实际执行产生；最终补丁在另一份干净源码上受独立 grader 检验。仅通过完整行为及回归、无多余修改的轨迹标为成功，失败轨迹保留实际失败标签。教师的一次完整成功轨迹和同题学生失败轨迹可分别提供正确行为与纠错机会

优先训练从 Gemma 自己的实际编辑状态得到的纠错动作。若 Gemma 找对位置并生成可应用的编辑却遗漏需求，恢复这个具体工作树与此前真实观察，让教师提出普通功能修正，然后离线换入候选代码。只在相同锚点、相同前缀的修正通过完整测试、原动作未通过时，接受这个纠错标签。这样收集到的监督目标与部署时学生真实面对的状态对齐。参考补丁派生的编辑可作为明确标识的补充来源，不混为教师自主成功

##### 统一轨迹格式

统一数据以结构化事件为准，模型的专用 chat template 在训练导出时应用。最小资产采用现有 dataset 与 output 目录，不另建多套日志协议

| 文件或记录 | 关键内容 |
| --- | --- |
| tasks.jsonl | task_id、repo、base_commit、问题描述、源码与依赖摘要、许可、分区、grader 身份 |
| rollouts.jsonl | rollout_id、task_id、teacher_model、采样配置、预算、事件序列、补丁摘要、来源 |
| 事件 | step、role、实际消息内容、tool_call_id、tool 名称、结构化参数、真实工具返回、退出码、耗时和 token usage |
| grades.jsonl | rollout_id、patch_sha256、缺陷和回归逐项结果、执行状态、完整成功标签、来源与费用 |
| train.jsonl | task_id、rollout_id、tools、原生 messages、目标动作、监督掩码与标签来源。失败和成功标签均保留在原始数据 |

同一事件结构可以接入 Qwen 的原生函数调用或 DeepSeek API 的结构化 tool_calls。复用现有 `posttraining/prepare_repair.py` 的工具 schema、`prepare_decisions.py` 的原生动作转换和 `train.py` 的 tokenizer 编码验证。转换期间对参数类型、调用与返回对应关系、完整上下文、原生序列化和终止信号逐项校验。保存真实观察，避免从文本猜测工具执行结果或把教师专用思考分隔符逐字放入 Gemma 监督目标

初始训练仍采用当前计划中的替换代码 token SFT 加基线正确状态 KL 约束。完整轨迹用于筛选、定位失败及构造监督，首轮不强制把长教师轨迹整段模仿。后续有足够同一状态下可区分的成功与失败动作时，再评估偏好训练或强化学习

##### 受控试验

先在已经校准的训练任务上获得经过独立测试的教师示范和学生失败后的真实接管，再用冻结 Harness 做动作回放和整题配对。完整实施、数据格式和进入独立确认的门槛见[执行计划](verified_recovery.md)
