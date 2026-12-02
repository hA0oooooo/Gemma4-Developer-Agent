##### 数据、训练与评测

| 入口 | 职责 |
| --- | --- |
| `prepare_data.py`、`prepare_repair.py`、`prepare_decisions.py` | 历史 SWE-Gym 编辑、补丁补全与公开轨迹决策数据的制备 |
| `teacher_api.py`、`teacher_rollout.py`、`trajectory.py` | 教师接口、受限普通功能样例的轨迹及数据导出 |
| `functional_repair.py`、`functional_variants.py`、`functional_dataset.py` | 固定函数修复基准、派生任务、CPU 校准、API 生产与样本导出 |
| `sample_functions.py` | 独立函数的学生 token 与原始概率采样、量化模型配对功能验证 |
| `opd.py`、`opd_worker.py` | 稀疏概率格式与教师评分 |
| `train.py` | LoRA 训练及 tokenizer 数据检查 |
| `submit_nebula.py`、`submit_opd.py` | 作业提交，复用同一运行入口 `nebula_entry.py` |
| `check_serving.py`、`solve_pair.py` | 量化部署检查及冻结 Harness 的配对评测 |
| `grade.py`、`external_eval.py` | 历史固定题集与外部普通功能题的独立评分 |

以上代码均位于 `posttraining/`。本轮实验选择、数据资格及实际验收状态统一见[当前研究计划](../research/verified_recovery.md)，历史数据与训练实测见[训练交接](../research/training_handoff.md)

##### 作业与产物

本地 API 教师从当前开发机访问模型端点，允许使用本机已连接的网络。部署配置和 API 凭据放在 Git 忽略的 `.venv/`。提交入口默认预览，实际运行需显式提交。训练与量化部署已有单张 MI308X 和 RTX 4090 的历史实测，两个 Qwen 教师的概率接口已有 MI308X TP4 的实机证据

训练交付以 `READY.json` 和权重摘要为准，教师评分以结果文件、摘要与 worker 终态为准，完整修复以独立配对评测为准。产物位置见[目录说明](layout.md)

##### 独立函数修复数据

从项目根目录运行，公开数据缓存及教师凭据不加入 Git。训练和留出清单在首次模型运行前固定

```bash
.venv/bin/python posttraining/functional_repair.py prepare --cache cache/functional-repair --out dataset/functional-repair
.venv/bin/python posttraining/functional_dataset.py qualify
.venv/bin/python posttraining/functional_dataset.py extend --input cache/functional-repair/evalplus.jsonl
.venv/bin/python posttraining/functional_variants.py
.venv/bin/python posttraining/functional_dataset.py qualify-variants
```

教师从校准通过的训练题生成完整函数，`teacher pilot`、`teacher production` 和 `teacher variants` 分批记账，`grade teacher` 在断网容器中筛选答案；已有请求按 task ID 复用。用 `submit_nebula.py --function-sample ... --function-benchmark` 在比赛量化底座生成固定文本答案，回读为 `student.jsonl` 后执行 `grade student` 和 `export`。训练及新权重通过实际保存重载后，在同一固定留出集上使用 `--function-benchmark --function-adapter ...` 比较原模型与候选。教师只用于数据生产，评测始终使用比赛底座。所有资格、评分与费用记录位于 `output/posttraining/functional-repair/`
