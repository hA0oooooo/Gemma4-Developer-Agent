##### 数据与训练

`posttraining/prepare_data.py` 从固定 SWE-Gym 快照构造局部编辑监督，导出隔离的 solver 与 grader 输入。训练与评测按仓库划分，数据校验和行为验收见[训练记录](../research/training_handoff.md)

`posttraining/train.py --prepare-only` 使用模型配置和 tokenizer 检查样本及监督边界。实际训练将固定 Gemma 4 31B CT checkpoint 解包为冻结底座，只更新文本网络 LoRA。GPU 依赖由 `posttraining/requirements.txt` 固定

##### 作业与推理

`posttraining/submit_nebula.py --help` 列出训练与推理入口。部署配置缺省读取被 Git 忽略的 `.venv/nebula.json`。硬件验收使用单张 MI308X 训练、单张 48 GB RTX 4090 推理

作业默认为预览，显式传入 `--submit` 才运行。训练传入 `--train` 及其 SHA-256。部署检查传入 `--adapter` 和带校验值的 CUDA 运行包。一次性验证传入 `--discard-output`，验证通过后临时产物随作业清理

训练交付以 `READY.json` 和文件校验值为准。推理检查比较原模型、零权重对照和候选 adapter。真实修复评测使用 `posttraining/solve_pair.py` 和 `posttraining/grade.py`，执行机需提供可用 Docker
