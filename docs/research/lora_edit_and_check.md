##### 编辑时机与补丁验证的 LoRA 微调

##### 他们发现模型慢在哪里

Nir Aberman 团队用比赛的 31B CT、ADK 和四张 L4，研究 Agent 怎么花完每题五分钟。他们先看了 60 次运行的 1,561 个模型调用。模型解码约用 14,162 秒，工具执行约用 817 秒，解码占两项合计的约 94%。在这套环境中，模型每轮生成了多少 token 直接决定它还剩多少时间。把单次输出上限调到 6,144，在一次 20 题比较中仍解出 7 道，却让丢失工具参数的次数从 11 升到 44。编辑调用通常包含新旧源码，直接截短输出有可能先截坏这些参数。[Find Early, Commit Late，§2–3](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)

接着他们从文件、代码片段和单次决策三个粒度定位延迟。模型通常在第 2–3 次调用就打开参考修复涉及的文件。为了区分「打开文件」和「已经读到该改的地方」，团队把参考 diff 的变更行和工具返回给模型的源码对齐，计算从变更行首次可见到首次修改这些行的间隔。120 次运行来自同样 20 道 Rich 题、两轮比较、每轮三个配置。108 次看到了变更行，其中 27 次最终没有修改这些行。成功组和失败组的修改前中位等待分别约 62 秒和 142 秒。成功组在修改后仍花了约 77 秒，约四分之一还做了第二轮编辑。提前编辑的直接价值是给测试和补改留时间。[Commit Anatomy，§2–4](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/commit-anatomy)

参考补丁在这里是离线的测量尺。比如模型读到的片段已经包含后来被修掉的条件分支，之后又花十次调用找同一处，记录就会出现较长的等待。看到变更行只是编辑就绪的代理标签，模型当时还可能缺少调用者信息。分析工具会报告有多少运行真正匹配到行级片段，因为早期版本曾回退到文件级匹配。公开的 120 条轨迹是诊断数据，训练的 442 个决策点则来自已解决的任务，统计口径与 120 条完整运行不同。[Commit Anatomy，§3–6](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/commit-anatomy) · [复现 Notebook](https://www.kaggle.com/code/niraberman/commit-anatomy-reproduce)

##### 他们怎样构造训练数据

团队从自己已解决的 18 道题中抽取 442 个决策点。样本输入是走到该位置时的交互上下文，监督目标是下一次工具调用。已有证据时，目标是 `edit_file`；还在定位时，目标是读取或执行搜索命令。比如同一道题先收到「错误发生在解析配置时」这条线索，下一步宜读入口。等调用者和失败分支都已读到，后面的上下文才适合监督编辑。保留两种状态可以检查 adapter 会不会把「更早动手」学成「信息不够也动手」。[Find Early, Commit Late，§4、§8](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)

他们用未量化的 BF16 底座训练 rank-8 LoRA，仅对目标工具调用的 token 计算损失，四张 L4 上训练一轮约 5.4 小时。评测时将 adapter 加载到比赛 W4A16 服务。第一次训练把工具参数按普通 JSON 文本渲染，生成的 29 次编辑只有 12 次有效。改成 Gemma 服务使用的原生序列化后，训练才稳定地改变编辑决策。这个对照提醒我们用部署时的模板和解析器回放样本，即使参数在人眼看来已经是正确的 JSON。[Find Early, Commit Late，§8](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)

##### 训练改变了哪些决策

团队固定留出 5 道题的 109 个交互前缀，其中 85 个已到编辑位置，24 个仍在搜索。每次只让模型从同一前缀继续一步。三次原模型回放在编辑就绪点的编辑率为 0–2.4%，在搜索点没有发出编辑。候选的编辑率随训练增加，但编辑锚点质量没有同步增加。[Find Early, Commit Late，§4、§8](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)

| 检查点 | 编辑就绪时发起编辑 | 仍在搜索时发起编辑 | 编辑的旧文本已在上下文中读过 |
| --- | ---: | ---: | ---: |
| 20 步 | 19% | 0% | 100% |
| 40 步 | 59% | 4% | 88% |
| 50 步 | 67% | 4% | 93% |
| 56 步 | 82% | 4% | 85% |

最后一列检查 `old_string` 是否在此前读过。它能发现模型写出没有读到的编辑锚点。即使锚点正确，补丁修改的逻辑仍须通过完整验证。第 56 步比第 50 步更常动手，编辑锚点指标却退步，单独最大化编辑率会偏向更晚的检查点。[指标与结果表](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)

##### 整题和公榜发生了什么

团队在 9 道未用于训练的完整任务上比较第 50 步 adapter。原模型解出 3 道，候选解出 4 道，首次编辑从 154 秒提前到 18 秒。不过在一步回放中，候选的 109 个决策点都没有输出思考内容，原模型有 46 个。9 道完整任务里，候选在 5 次运行中把工具调用写成普通文本。作者将思考通道的变化与只监督工具调用联系起来。公榜训练 adapter 与零权重 adapter 都为 0.12，关闭 LoRA 的基线此前为 0.15 和 0.13。这里有局部行为改变的证据，完整修复的稳定收益仍未测到。[整题运行与比赛结果](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late)

同一团队在四张 L4 上启用 rank-8 零权重 adapter 后，解码吞吐从 34.1 降到 30.6 tokens/s。两种运行的有效权重相同，后者仍启用了 LoRA 服务路径。训练 adapter 对比零权重版，可以看学习带来的额外效果。训练 adapter 对比关闭 LoRA 的原模型，可以看部署后在同一时限内是否多修好题。另一轮只训练编辑后的检查，模型曾重复运行同一条测试命令 144 次，9 题只解出 1 道。构建验证样本时，需要覆盖测试失败后修改代码，以及证据充分后停止检查并提交这两种决策。[训练及服务对照](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/find-early-commit-late) · [作者的后续分析](https://www.kaggle.com/competitions/gemma-4-developer-agent/discussion/758968)

##### 公开轨迹的实际可用数量

复核作者公开数据 `niraberman/gemma4-commit-anatomy-traces` 的原始压缩包，约 1.8 MB，CC-BY-SA 4.0。包含两轮共 120 个解析后的 ATIF 轨迹、对应最终补丁和运行摘要。摘要中作者标记 solved 的共有 38 次，来自 9 个不同 issue，其中 35 次未标记 scratch 文件泄漏。原始系统提示和任务描述被替换为占位符，补齐任务描述需使用比赛公开题源，系统提示与工具协议需匹配我们冻结的 Harness。保留作者标签与本地独立审核的区别。实际压缩包与授权元数据已获取，原始 SHA 和统计记录保存在实验回执。[公开数据](https://www.kaggle.com/datasets/niraberman/gemma4-commit-anatomy-traces)

##### 对我们下一轮训练的影响

沿用决策点格式，保留继续定位、开始编辑、测试失败后纠错、证据充分后提交的真实上下文。先在固定前缀上验证模型会不会选对动作、思考与调用协议是否正常，再在相同 Harness 下测整道修复。这样能区分模型选错了下一步、选对却没发出可执行调用，以及工具执行成功但补丁逻辑仍不完整三种失败。[我们的训练设计](private_leaderboard_training.md)
