##### 在真实编辑位置训练 Gemma 4 修全一个缺陷

保留已获公榜 0.17 的 31B Agent，下一轮只挑战一个假设：当模型已经找到正确位置、也发出了合法编辑时，用经过独立测试的替换代码训练它，能否多修好完整 issue，同时保住原来会做的题。复用已有的单张 MI308X 训练与 RTX 4090 比赛模型推理、轨迹采集和整题评测链路，均以 Nebula 的实际作业回执验收。先花 CPU 时间补齐评测，再决定是否值得用卡

2026-11-27 通过 Kaggle 只读接口复核，最高分仍为 0.17（57485865），最近一份已评分提交为 0.00（58898818）。下一轮的成功条件是独立题上净增完整修复、整批耗时可接受，最后把通过确认的同一个 ZIP 送评。只有官方回执能更新比赛成绩，奖牌由最终私榜决定。[比赛与正式提交记录](https://www.kaggle.com/competitions/gemma-4-developer-agent/submissions)

##### 为什么训练替换代码

上一轮八题对照中，基线 4/8，Repair Lab 历史包 3/8。后者多修好 Custodian，丢掉 PySMT 和 Tablib，总耗时增加 35.2%。尤其值得看的是两臂都失败的 Pyflakes：原模型已通过类体中一项 global/nonlocal 行为断言，仍漏掉两个 unused 声明的分支。Pyxform 的普通文本回归通过，属性空白要求仍失败。基线八题全部有补丁，工具参数错误为零。这里看得到内容层面的损失，也看得到它的边界：Custodian 的基线补丁夹带临时文件，属于补丁范围问题，单独统计。以上是已接触开发题，只用于解释机制。逐题证据在 `output/posttraining/verified-recovery/screen-grades.jsonl` 和 `screen-result.json`

| 可复核的研究结果 | 本轮采用的做法 |
| --- | --- |
| Repair Lab 第 9 版保留了 exp021 历史包，作者报告 0.22；已复核源码 SHA 与上次相同。本项目已完成该包的八题对照 | 封存实际评分字节、逐题记录独有成功和耗时。沿用我方 0.17 配置 |
| Nir Aberman 团队测量「读到目标代码」到「首次改动」的间隔。其 50 步 adapter 在九题里由 3 题升到 4 题，作者报告训练与零权重 adapter 公榜同为 0.12 | 用真实请求前缀定位编辑决策，同时设置原模型、零权重和实际权重对照。编辑提早本身不给训练奖励 |
| 本项目旧局部编辑 SFT 为 0/18 对 6/18，缩小更新后为 3/18 对 7/18，修正终止符后的 SFT 为 0/6 对 4/6。最后一轮基线 0 次工具参数错误，候选 6 次 | 保留同一原生模板，把监督缩到代码 token；另用基线正确状态约束工具选择、终止和正常编辑 |
| SWE-Gym 用可执行仓库、测试与筛选后的轨迹训练软件工程 Agent；SCoRe 发现模仿离线纠错轨迹可能因错误分布不同或行为单一而失败 | 训练状态由自己的冻结 Agent 产生，目标在同一工作树执行验证。SCoRe 的结果来自数学与 HumanEval，不能换算成本比赛的收益 |

原始材料可分别核查 [Repair Lab 源码](https://api.kaggle.com/v1/kernels/pull/denpugovkin/gemma-4-repair-lab-compare-before-you-submit)、[Commit Anatomy 复现 Notebook](https://www.kaggle.com/code/niraberman/commit-anatomy-reproduce)、[Find Early, Commit Late](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)、[SWE-Gym](https://arxiv.org/abs/2412.21139) 和 [SCoRe](https://arxiv.org/abs/2409.12917)

##### 先确定哪些题有资格评分

1. CPU 先核对题目接触表，按上游仓库、fork、issue/PR、base commit 和补丁近重复分组。比赛公开四仓、已跑过的八道开发题及历史验收仓禁止进入新训练或独立确认；历次训练仓、模型已运行过的外部仓全部从独立确认排除；已有 11 道确认题及其仓库继续封存。开发八题始终单列。私有仓库的具体技术分布未知，按普通 Python 库的可观察行为、输入边界和回归风险选题，不猜隐藏题
2. 确认集先补足 24 个不同仓库。复用已通过的 11 题及冻结摘要 `cddf438895ed63e715a27549b262e099073efc4b40bc3f190e3d6d7753260b6a`；先恢复旧候选缺失的公开依赖，仍不足时，从预先定序的 SWE-rebench 普通功能题补 13 个缺口。新候选上限 60，按固定数据修订和任务 ID 哈希排序，在看到任何模型结果前锁定全部 24 题。每个跳过项保留理由。仍不足 24 就在 CPU 阶段结束，保留已有资产
3. 校准在隔离的干净副本上做。空补丁须触发全部预定缺陷断言，参考生产补丁须修复全部断言且保住原有回归。对多个独立要求预先准备至少一个只完成部分要求的负例；验收方式可能误伤等价实现时，额外跑一个等价正例。用退出码、收集到的测试 ID 和测试结果共同判定。收集失败、缺包、超时的验证器不能产出修复标签
4. 训练与动作回放使用另一组仓库。首选 SWE-rebench 的可执行 Python issue，优先具有确定性本地测试、至少两个可区分行为且可局部修复的题；只选人工复核过的普通功能缺陷。先看 issue 和环境资格，按记录的公开版本、仓库许可和比赛外部数据条款入选。每题分别保存 solver 所需的 issue、缺陷快照和依赖，以及仅供 grader 的参考修复和独立测试；移除可见仓库历史及上游答案。禁止把确认集搬去补训练量。允许从许可清晰的 Qwen 27B 或经条款确认的 DeepSeek API 获得结构化教师轨迹，按独立 grader 筛选，详见[教师轨迹调研](teacher_trajectories.md)。[SWE-rebench 数据字段与许可](https://huggingface.co/datasets/nebius/SWE-rebench/blob/main/README.md) · [数据构造论文](https://arxiv.org/abs/2505.20411) · [比赛规则](https://www.kaggle.com/competitions/gemma-4-developer-agent/rules)

##### 复用已经验收的训练与推理链路

训练已有实机证据：从比赛 QAT W4A16 compressed-tensors 权重解包为 BF16，冻结底座，在一张 MI308X 上对文本注意力 q/o 投影做 LoRA，历史 48 步训练峰值约 64 GiB。部署仍加载原始打包权重和独立 PEFT adapter。这里的 QAT 是上游模型的量化来源；本实验采用反量化底座上的普通 LoRA，没有新增 QAT 训练，也不需要下载另一份原始 BF16 模型。原生工具能力来自已有指令模型，本轮只适配其代码编辑行为。[Google 模型卡](https://huggingface.co/google/gemma-4-31B-it-qat-w4a16-ct) · [Gemma 4 技术报告](https://arxiv.org/abs/2607.02770) · [项目训练验收](training_handoff.md)

既有 MI308X 训练与 48 GB RTX 4090 CUDA 推理已完成真实验收。后续直接使用现有 `posttraining/submit_nebula.py` 与对应运行包。训练任务输入及权重 SHA、PEFT 训练回执、量化模型的固定前缀回放、完整修复和独立 grader 都从 Nebula 作业核实。新候选提交前用零权重与非零权重探针检查 adapter 确实生效。RTX 4090 和官方 L4 仍有速度和运行差异，正式分数取自 Kaggle。[训练及量化部署记录](training_handoff.md) · [现有作业入口](../workflow/gpu_training_guide.md)

##### 怎样从一次失败编辑得到训练样本

不要求等到模型碰巧自己改对第二次。训练标签来自同一位置的两次离线执行。冻结基线用比赛工具实际解题，在每个编辑前保存原生请求、已见文件片段、工作树 diff 和剩余预算。每题按时间顺序只取第一个合格的状态，避免一个长轨迹占满数据

- 原动作必须是可解析、可应用且锚点唯一的生产代码编辑。将它作用于编辑前工作树，运行独立 grader，记录它实际通过和漏掉的行为。如果该题最终被基线自行修好，归入能力保留样本，避免把有意的中间步骤标成坏动作
- 对最终未解决的训练题，先找该模型真实后续编辑中可在相同位置重放的修正；没有时由经过资格筛选的教师在相同可见前缀与工作树上提出修正，必要时再从已获许可的参考生产 diff 提取同一锚点的替换。保持历史、文件路径和旧文本完全相同，只替换 `new_string`。候选单次写入这个真实工作树后，必须通过全部缺陷、边界和回归检查。需要额外文件、隐藏前置修改或扩大锚点的例子直接跳过。来源标明「学生自主修正」「教师修正」或「参考补丁派生」，后两者不计作学生自主成功
- 例如，模型已读到一个格式化函数，原编辑修正列表输入，却漏了同一接口的空输入。用两份相同的编辑前副本分别应用原动作和候选动作，分别测试列表、空输入和原有标量行为。只有修正覆盖三者才有训练标签。Agent 可见的上下文保持历史原貌，参考答案和 grader 的失败信息不会送进请求
- 每条保留 `repo/base_commit/issue`、请求与工作树摘要、两个动作、各自 verdict、标签来源和独立测试身份。无准确原始前缀、上下文超长且需截去证据、修改测试、硬编码样例或污染工作区的样本剔除。失败动作保留供回放；与参考源码逐字相同不作为成功标准

上轮审计在已有 18 道外部题中确认的自有纠错状态为零，最多六题值得进一步核对；Nir 的 120 条轨迹来自 20 个 issue，工具配置不同。因此先做有界采集：预排最多 72 个新 issue，其中 48 个用于训练，24 个来自另外的仓库用于动作回放。按训练池的预排顺序先取得 12 道环境与语义校准均通过的任务，再逐题完成配对标注，至少取得 4 个不同 issue 的有效纠错标签才继续。训练池最终至少 16 个纠错 issue、覆盖至少 4 仓，另有 16 个已验证正确的能力保留状态、来自至少 8 个 issue；回放池至少 6 个纠错和 6 个正确状态、各来自不同 issue。保护状态选自经过整题验证的基线运行，覆盖读取、编辑、验证后停止三种行为。超额按预排顺序取，每题至多贡献一条纠错样本，单个仓库至多占训练纠错样本的四分之一。达不到产量即记录分母和淘汰原因并结束；计划中的数量是最低实验条件

##### 教师数据与逐 token 蒸馏

教师 API 统一 OpenAI 兼容协议，配置只留本地。DeepSeek V4.1 Flash 和 GLM-5.3-Flash 可用于直接示范及接管纠错。Qwen3.8-27B 和 Qwen3.8-Flash-Next 提供原始 token 概率。只处理经过人工审核、许可明确的公开普通功能缺陷，独立确认集不参与教师任务

| 代码 | 职责 |
| --- | --- |
| `teacher_api.py` | 按配置调用教师；提取结构化动作、usage，保留本轮 API 私有思考字段供同会话回传 |
| `teacher_rollout.py` | 从题首或已记录的工作树开始，执行已审核 Python 源文件的读取、唯一替换与提交，保存事件和最终 diff |
| `trajectory.py` | 校验工具调用 ID、工作树连续性与失败分支，依据独立评分导出原生 Gemma 监督行 |
| `opd.py` | 真实学生 token 与 Qwen 模板对齐、指定候选 raw logprob、稀疏 reverse KL |
| `train.py` | 旧动作格式、替换代码掩码和稀疏概率训练入口；新数据按 issue 等权抽样 |
| `submit_opd.py`、`opd_worker.py` | 有界教师评分作业，模型和运行时通过私有 profile 指定 |

##### 直接示范与失败续跑

采集入口接受审核后的任务 JSON，包含 `instance_id`、`split=train`、`review=ordinary-functional`、公开 `messages` 和明确选定的生产 Python `files`。默认只提供结构化读写与状态、提交工具。当前实现是受限源文件工作区，完整比赛 Harness 工具语义、实际命令测试反馈及任意工作区恢复仍需要后续独立验收

API 配置放在被忽略的 `.venv/teacher-api.json`，字段为 `base_url`、`api_key`、`model`，可选 `extra`。教师名称从配置获得

```sh
python posttraining/teacher_rollout.py --case CASE.json --output RUN_DIR
python posttraining/teacher_rollout.py --case CASE.json --parent FAILED/rollout.json \
  --parent-grade FAILED/grade.json --output RECOVERY_DIR
python posttraining/trajectory.py --rollout RUN_DIR/rollout.json --grade RUN_DIR/grade.json \
  --output train.jsonl --code-only
```

采集端保留原始调用与返回，按事件保存编辑前后文件摘要。续跑用独立失败回执选分界，重放学生前缀并核对观察与文件摘要；也支持显式 `--cut`。原失败轨迹独立保存。教师从分界状态继续，学生前缀始终仅作上下文。全量补丁需在独立干净副本上检查缺陷、边界、回归与修改范围。现有 `external_eval.py --teacher-rollout` 复用先前校准的独立测试，自动批准最终有效的教师编辑；评分记录绑定 rollout、patch SHA、grade ID 及经审核的教师事件 ID。失败和未批准事件不出训练标签。代码模式只监督原生模板中 `new_string` 的完整 token，整动作模式包括原生停止信号。拒绝超长、重复及不一致记录

##### Qwen 逐 token 蒸馏

两套 Qwen 权重分别使用已核对的 TP4 推理配置，模型与运行时路径从被忽略的配置读取。命令默认预览；实际 GPU 验收加 `--submit`

```sh
python posttraining/submit_opd.py --profile PROFILE --name RUN_NAME --minutes 40
python posttraining/submit_opd.py --profile PROFILE --name RUN_NAME \
  --input dataset/POSITIONS.jsonl --input-sha256 SHA256 --submit
```

训练首版在真实学生采样的替换代码 token 上做条件 reverse KL。采集记录须含学生实际 `input_ids`、`policy_sha`、`student_template_sha`、原生消息及逐位置 `student_top_logprobs`。教师模板中找到相同 code span 后，仅保留双方字节边界相同、候选增量可一对一映射的位置。从可用的学生概率候选中按分数取最多 16 项。教师强制追加每个候选 token，通过 prompt logprob 读取该 token 的原始概率，记录双方保留质量。使用候选集合归一化后的 reverse KL；与全词表蒸馏的差异需单列。学生采集可在本地 API 配置中打开 `capture_tokens` 并记录冻结 `policy_sha` 和 `student_template_sha`。用 `teacher_rollout.py --actor student` 采集，再用 `trajectory.py --student` 导出原始采样记录。该接口仍待比赛量化底座实机验证。[严格对齐的研究依据](https://arxiv.org/abs/2610.08448)

至少 4 个 issue、128 个合格位置、严格对齐覆盖率 30% 及双方保留质量中位数 0.5 为预置探索门槛。数值验收比较直接 KL、同分布零损失、跨 tokenizer 边界和指定 token 的批次一致性。模型概率验证、真实 rollout 采样、更新和完整修复需分别取得证据

先用 12 道校准题比较两类 API 的真实修复率、可导出 token 数和每条合格轨迹成本，满足原计划数据门槛后执行 SFT。OPD 只作为通过开发筛选的 SFT 的后续增量实验，与等更新步数 SFT 延训对照。只有满足原始基线门槛且比两种 SFT 对照的较高结果多修至少一题、无丢失，才选 OPD 进入独立确认。API 输出训练许可、实际教师预算与完整作业回执分别登记

##### 首个 SFT 候选的训练与回放

从零初始化一份 rank 8、alpha 8 的 q/o LoRA，冻结底座及其他参数。复用 `posttraining/train.py` 的量化解包、模板、保存与重载。执行时仅扩展监督掩码和保留项。纠错样本只对原生序列化中替换代码对应的 token 计算交叉熵，逐样本取均值；验证分词边界和原位解码。工具名、旧文本、请求历史、格式分隔符及终止符不计入这项损失。作为输入仍完整保留它们和模型实际生成的可用前缀

每步配一条纠错和一条保留样本。后者在原决策起点、动作内容及终止附近固定至多 8 个预测位置，以关闭 adapter 的同一底座为教师，用前向 KL 约束候选分布。仅计算所选位置的 logits，教师停梯度，两次前向顺序执行。预置损失为平均代码交叉熵加 0.1 倍平均保留 KL，AdamW 学习率 1e-5，梯度裁剪 1，有效 batch 为一对状态，每个纠错 issue 过一遍，最多 32 次更新，仅保留末步。若一个样本超出预置 8192 token 上限则剔除并重新核对数据门槛。先验参数只定义一次可解释的小实验，历史短上下文的峰值显存不能外推到这一长度

重载需核对 adapter 文件 SHA、零初始化等价、实际更新非零、logprob 的确定性变化以及 worker 成功退出。随后用留出的原始前缀分两种回放：从真实序列中替换值开始之前的位置自由生成该值，离线放回原动作并在工作树上实测；原生模板中排在该值之后的字段保持不可见；从决策起点自由生成下一动作，检查原生分派、可应用性和终止。相对同设置基线至少多修对 2 个留出编辑，预先固定的纠错与保留回放各取 6 个，6 个原本正确的保留状态全部保住，无新增非法动作，才做整题评测。保留读取/停止按语义和分派判断，允许等价命令；正确编辑用行为测试判断

这轮优先 SFT，因为同一位置可得到经执行验证的正确代码。DPO 还要证明两种动作的偏好在不同前缀稳定成立；在线 RL 则需同题多次采样、可区分的成功奖励及可信环境。当前瓶颈是合格纠错状态的产量。若连上述 12 题都产不出足够样本，增加 RL 采样没有现成的成本依据。两者均不列入本轮备选作业

##### 整题对照、预算和提交

固定 A 为 `output/archive/baseline-kaggle.zip`，摘要 `baea5d6b2c006d4ac758f79b5cfb2c500eefa84e08b37cc1f220e2a72ccf7563`。固定 B 为 A 加唯一候选 adapter。两臂采用各自真实部署方式，A 关闭 LoRA，B 启用 LoRA；零权重只用于拆解服务开销。冻结同一模型、依赖、开发与确认清单、seed、采样、24 次工具上限、40 轮、每题 5 分钟。每题两份独立工作树，按题号交替 A/B 顺序。超时留下的补丁照常评分；基础设施失败仅重评同一份已保存补丁，缺少有效配对的批次不能晋级

| 阶段 | 拟定单卡 worker 时间上限 | 进入下一步的条件 |
| --- | ---: | --- |
| 评分器与仓库划分 | 0 GPU 小时 | 24 题已封存，训练及动作回放候选、顺序和排除项已登记 |
| 既有量化推理资格复用与必要核验 | RTX 4090，0.75 小时 | 原始 CT 加载、零更新和已知非零回放、真实工具与整题评分通过 |
| 冻结模型采集 | RTX 4090，7 小时 | 前 12 题满足产量条件，最终纠错与保留样本达到上述下限 |
| 一轮训练、重载、状态回放 | MI308X 与 RTX 4090，合计 1.5 小时 | 正确替换净增至少 2，原正确状态无损失 |
| 已接触八题配对 | RTX 4090，2 小时 | 净增至少 1 题，基线独有通过数为 0，累计 Agent 耗时增长不超过 10% |
| 24 题独立配对 | RTX 4090，5 小时 | 净增至少 2 题，新增成功覆盖至少 2 仓，耗时增长不超过 10%，整批预算核算通过 |

原比赛模型相关试验的 worker 总上限仍为 16.25 卡时，MI308X 和 RTX 4090 分阶段单卡使用。额外教师部署或 API 调用是独立预算，执行前根据实际可用入口、价格和许可确定。7 小时采集和 5 小时确认允许按现有单作业时限拆为固定分片，采集先单列 12 题，确认全部完成前封存各分片成绩。各阶段包含 worker 启动、环境准备和运行；排队另列，平台单价未知。执行时按实测卡时与团队费率核算费用，预算到点就结束。只发现兼容性问题时，GPU 暴露上限为 0.75 卡时

两批整题报告各自的配对胜、负、平、逐题 verdict 和净增，另列空补丁、非法参数、超时、测试范围违规、工具数、生成 token、两臂墙钟、峰值显存与实际卡时。确认集报告配对差的区间，例如按仓库重采样的 95% 区间；24 题净增 2 只是使用一次正式提交的决策线。开发八题的历史 4/8 来自另一块卡，本次判定一律用相同 RTX 4090 后端同时段的 A

比赛整批约 120 题、12 小时，包括环境准备，不含外部补丁验证。按 120 题串行、每题跑满 5 分钟的保守情形，会话已占 10 小时，启动、建环境、会话超时尾部和编排合计只有约 2 小时余量。将可比官方日志中的启动和每题非会话开销，与本轮长尾一起列出，再按实际调度方式估算；另列非会话每题 30、60、90 秒的情形，分别增加约 1、2、3 小时。无可核查的参考或估算触及 12 小时，保留本地结论。本地 RTX 4090 和官方 L4 的分钟数不能直接互换。[官方评测](https://www.kaggle.com/competitions/gemma-4-developer-agent/overview) · [环境与计时差异](execution_alignment.md)

在独立确认前，从 A 的四个成员构建候选，根 `agent.yaml` 只加 `adapter: repair`，添加 `adapters/repair/adapter_config.json` 和 `adapter_model.safetensors`。用 `src/build_submission.py` 生成唯一 ZIP、校验官方 schema、模型标识、允许成员和大小，记录 ZIP 与成员 SHA；确认两臂从封存 ZIP 解包运行。确认通过后提交这个原文件一次，记录 submission ID、官方终态和分数。已有已评分基线保留。Kaggle 本次只读查询返回主赛截止为北京时间 2026-12-03 07:59，建议 12 月 1 日中午前完成独立确认，为平台评分留时间。[官方时间表](https://www.kaggle.com/competitions/gemma-4-developer-agent/overview/timeline) · [提交格式](../harness/harness.md)

后续执行产物沿用已有目录职责：题目、分区、回放样本在 `dataset/edit-recovery/`，唯一可部署权重在 `model/adapters/`，协议、卡时、逐题结果和候选 ZIP 在 `output/posttraining/edit-recovery/`，可重建依赖在 `cache/`。本计划只规定将来的产物。上一轮实验的配对报告、数据审计和确认集摘要仍按原路径保存在 `output/posttraining/verified-recovery/`

##### 执行记录（2026-11-27）

复用上一轮 11 道封存题，从剩余 OOD-C 和新取的 SWE-rebench 普通功能问题中完成额外 16 道校准，按旧候选顺序优先、其余任务 ID 哈希顺序补足 13 道，最终封存 24 个互异仓库。源数据文件、参考、验证器与模型输入分别固定摘要。Tenacity 的部分修复仅支持固定等待，仍有三类等待策略失败；Wheel 的部分修复允许有效构建标签，仍有两项无效标签断言失败。新增 28 个源码、依赖与清单对象共 85,435,157 字节，全部独立回读 SHA-256 一致。独立确认题尚未运行任何待选模型

封存文件 `dataset/edit-recovery/confirmation-panel.json` 的 SHA-256 为 `61097355ebb32f372895a8b4b3cb36d7f8efac2637f6e47f7772a51baa8283e7`；其评分侧另存 `confirmation-grader.jsonl`。训练与回放候选 `training-candidates.json` 预登记 48 与 24 道普通功能问题，各自四个仓库且互斥，完整环境与语义资格仍需逐题确认

AMD 环境依据官方 vLLM 0.19.1 发布，公开 ROCm 轮包目标为 7.2.1，既有训练镜像为 7.0.2，因此资格实验采用同版本官方 ROCm 容器；单卡 worker 上限 45 分钟，当时要求未取得通过资格前不训练或产生线上候选。[vLLM 0.19.1 ROCm wheel](https://wheels.vllm.ai/rocm/0.19.1/) · [官方容器版本](https://hub.docker.com/r/vllm/vllm-openai-rocm/tags)

资格作业收到平台准入拒绝，原因是外部官方容器 manifest 访问超时。已停止作业并复核终态 KILLED，平台 GPU 用量 0，worker 未进入模型运行。内部较新 PyTorch 镜像仅确认存在入口，尚无对应 ROCm／vLLM 版本及 CT＋LoRA 实测证据。首批 12 道训练任务经 CPU 校准及已知环境问题重试，合格 2 道，仍需继续补足可执行训练题。本轮没有采集新模型轨迹、训练 adapter 或 Kaggle 提交。结果、失败回执与候选资产身份保存在 `output/posttraining/edit-recovery/`

根据后续用户确认，恢复此前实际验收的 MI308X 训练、RTX 4090 轨迹采集及量化推理链路，前述 AMD 资格失败仅作为历史记录。教师路线的来源、结构化日志与筛选条件见 [可执行软件修复题与教师轨迹蒸馏](teacher_trajectories.md)。本阶段只完成调研与方案更新，未新增 GPU 作业


##### 教师适配验收（2026-11-27）

| 检查项 | 实测结果 |
| --- | --- |
| DeepSeek API 独立解题与续跑 | 受限 Python 格式化样例各通过 4 项独立断言，生成 3 和 4 条可编码监督行；续跑保留人为构造的失败前缀，代码目标含 8 个完整 token |
| 真实公开普通功能题 | Arrow 的空补丁与 16 项缺陷断言未通过的非空补丁均被拒收，生成 0 条训练标签 |
| Qwen3.8-27B | 4 张 MI308X，实际 worker 成功；单序列评分四个指定 token，重复 logprob 最大差值 0.0，含暂存、初始化和评分约 244 秒 |
| Qwen3.8-Flash-Next | 4 张 MI308X，实际 worker 成功；同一评分契约，最大差值 0.0，含暂存、初始化和评分约 534 秒 |

两种 Qwen 均从共享权重一次暂存到 worker 本地，保存所有暂存文件 SHA；四卡重复直接读取共享挂载显著拉长模型加载。原批量评分的最大 logprob 偏差分别为 0.0599 和 0.0934，超过 0.03。实现固定单序列调度后，两种模型均在原阈值下通过。运行时固定 ROCm 镜像 ABI，按依赖解析报告的 artifact 与散列安装。原始概率与完成回执独立回读校验

本轮验收的是接口、样本导出、教师评分和训练器数值读取。实际比赛 Gemma 自采样 token 端到端接入、完整 Harness 的接管、GLM 实际 API、新 LoRA 更新及本地配对修复率仍待验收。未提交比赛或更新官方成绩
