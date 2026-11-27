# 低秩权重编辑的行为回放与跨仓库验证

##### 他们要修的具体问题

Özgün Genç 团队研究 Gemma 4 E4B 的一个窄行为。Agent 用 `edit_file` 提交文件路径、要匹配的 `old_string` 和替换用的 `new_string`。源码中原本是一个真实换行，工具输出序列化后可能显示成反斜杠和字母 n。E4B 有时把显示形式原样复制回工具参数，编辑器在源码里就可能找不到要替换的文本。因为当时的文件、模型看到的上下文以及发出的编辑参数可以恢复，作者能针对这个错误做固定输入的回放。找到旧文本只是第一道检查，替换后的代码仍可能无法编译或遗漏需求。[Frontier Models as Weight Editors，§1–2](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#2-method)

##### 怎样构造权重修改

作者先把四个公开仓库的训练调用和跨仓库的测试调用隔离。构造权重修改的模型可以读取 E4B 权重，并在限定次数内请求生成结果、激活或 token 概率。第一轮希望提高所有旧文本的匹配率，得到的修改没有超过随机对照。第二轮把目标缩小到错误转义，允许闭式拟合，例如最小二乘，权重编辑分支不运行梯度反传和迭代优化。这样能检验利用模型内部信号构造一个小更新是否有效。[两轮实验设置](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#2-method)

代表性候选来自 Claude Fable 5.1。它在 E4B 最后一层 MLP 的 `down_proj` 加上 rank-2 修改。对该层输入 $x$，输出从 $Wx$ 变成 $Wx + B(Ax)$。$Ax$ 的两个分量分别从激活里检测模型是否即将生成转义换行或转义引号，$B$ 将这些信号映射回隐藏状态的修正方向，试图提高真实字符的相对概率。另一条 Opus 路线在倒数第二层加入低秩触发信号，再改变最后一层部分神经元的作用。作者后来在 `weightprog` 里公开了此类修改的构造器、行为对照和 PEFT 导出。导出时将模块的 LoRA alpha 设成它的 rank，使默认的 alpha/r 缩放等于 1，部署时仍得到原来的低秩更新。[实际修改与定位](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#2-method) · [PEFT 导出实现](https://github.com/ozgung/weightprog/blob/main/src/weightprog/edits.py)

##### 怎样回放和验收

团队保留了来自 101 道题、69 个留出仓库的 320 次编辑调用。回放恢复原始提示、模型在旧文本之前已经生成的前缀和当时的文件，从相同位置重新生成旧文本。每条分别跑贪心和温度 0.6 两次，共 640 次生成。原模型在回放中复现了 103 次已记录匹配失败中的 95 次，以及 213 次已记录成功。这个复核说明回放可以用来比较这批调用上的行为。[回放协议与复核](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#2-method)

每个候选与原模型和两份随机修改比较。随机修改作用在相同位置，rank 和改动矩阵的 Frobenius 范数相同，方向随机。零权重对照可以测部署路径，等幅随机修改用来检验选出的方向是否比任意小扰动更有效。团队预先固定了目标转义错误要少于原模型和随机对照，同时设置三条保留条件。[随机对照与评分实现](https://github.com/ozgung/gemma4-weight-edit-study/tree/main/weightprog_study/src/weightprog_study/gate)

| 保留项目 | 阈值 |
| --- | --- |
| 旧文本可匹配 | 按题平均的匹配率最多下降 1 个百分点 |
| 保护已有的正确调用 | 每种采样方式下，213 个原本可匹配的调用最多丢 2 个 |
| 替换后代码可编译 | 成功应用的 Python 编辑中，编译失败率最多增加 2 个百分点 |

编译检查需要同时重新生成旧文本和新文本，因为运行时的反转义兼容处理可能同时改变两段。前两项能检查编辑是否找对位置，第三项进一步检查代码写进去后是否仍具有合法语法。[保留条件](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#2-method)

##### 局部改善有多大，付出了什么代价

640 次生成中，原模型有 100 次出现错误转义，同尺寸随机修改留下 99–102 次，三份定向修改分别留下 77、47、25 次。但取两种采样中表现较差的一种，它们分别丢失了 3、5、11 个原来有效的调用，全部超过预先允许的 2 个。作者还做了梯度训练对照。与 Fable 修改位置、rank 和幅度相同的 LoRA 用 39 个能确认正确旧文本的调用训练，转义错误降到 23 次，同时丢了 13 个原本有效的调用。适配全部线性层的另两组进一步减少转义，仍没有满足保留条件。换用梯度训练同样要测对原有能力的影响。[回放结果与梯度对照](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#3-results)

这类错误与整题修复率脱节有一个具体原因。标准 Harness 在匹配失败时会尝试将部分转义还原后重试。即使模型生成的参数变得更干净，原先某些错误也已经被工具救回。作者事后用同一批生成结果关掉反转义重算，两份权重修改的匹配率分别提高了约 4.1 和 7.3 个百分点。这项对照只改变事后评分规则，没有让完整 Agent 在关闭兼容处理的环境里重新解题。[反转义对照](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/writeup-3000.md#31-targeted-change-and-preservation)

##### 放到真实 Agent 后还有没有收益

团队选了回放中综合表现较好的 Fable 修改，导出为 PEFT adapter，先在 W4A16 服务中复核行为，再用新收集的 OOD-C 题组做预先设定的完整任务比较。OOD-C 来自 SWE-rebench 的 186 道题、148 个 Python 仓库，和训练及早期题组分离。全部题都能用于观察 Agent 的工具行为，其中 53 道通过完整的评分校准。参考修复在主要环境反复通过，空补丁能复现缺陷，参考修复在另一 Python 环境也能通过。[OOD-C 构造和校准](https://www.kaggle.com/competitions/gemma-4-developer-agent-paper/writeups/tools-held-out-tasks-agent-written-weight-edits)

| OOD-C 设置 | 错误转义率，原模型／Fable／随机 | 完整修复数，原模型／Fable／随机 |
| --- | --- | --- |
| 关闭思考 | 15%／3%／16% | 7/53、9/53、7/53 |
| 开启思考 | 7%／1%／8% | 8/53、7/53、7/53 |

两套配置都复验了转义错误下降，完整修复数只差一两题，变化方向也不同，因此作者没有确认整题修复收益。两次实验各有自己的原模型对照，不能用 15% 和 7% 直接推断思考模式的影响。[完整任务结果](https://github.com/ozgung/gemma4-weight-edit-study/blob/main/docs/paper/full/paper-full.md)

##### 对我们下一轮训练的影响

优先借鉴的是评测顺序。先在当前 31B 上冻结一批原本能有效编辑的调用和一批真实失败的调用，候选既要修复目标失败，也要保住原本正常的动作。再在真实量化推理上回放参数、检查补丁，最后才用经过复核的 OOD-C 题比较整题修复和时间。E4B 的最后一层修改依赖该模型的激活和错误类型，我们应从 31B 自己的失败轨迹选择要训练的行为。[我们的评测设计](private_leaderboard_training.md)
