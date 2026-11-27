##### 研究入口

固定已评分 0.17 Harness，用配对实验验证模型微调的效果

| 文件 | 唯一职责 |
| --- | --- |
| [在真实编辑位置训练 Gemma 4 修全一个缺陷](verified_recovery.md) | 冻结评测、纠错数据、权重训练与正式提交 |
| [可执行软件修复题与教师轨迹蒸馏](teacher_trajectories.md) | Qwen 与 DeepSeek 教师选择、真实工具轨迹、数据验收与后训练 |
| [harness_closeout.md](harness_closeout.md) | 最终Harness结论、公开方案比较与正式评分边界 |
| [execution_alignment.md](execution_alignment.md) | 本地与公开官方执行环境的一致、差异及未知项 |
| [private_leaderboard_training.md](private_leaderboard_training.md) | 私榜约束、外部数据、SFT 与 RL 验收方案 |
| [编辑时机与补丁验证的 LoRA 微调](lora_edit_and_check.md) | Nir Aberman 团队的决策点训练、部署对照和结果 |
| [低秩权重编辑的行为回放与跨仓库验证](low_rank_edit_validation.md) | Özgün Genç 团队的权重编辑、动作回放和 OOD-C |
| [零权重 LoRA 对照与下一轮训练选择](first_turn_comparison.md) | 首轮生成诊断、策略内蒸馏与强化学习进入条件 |
| [真实决策点与原生终止信号的 SFT](decision_sft.md) | 纠正终止信号后的小更新训练与完整修复对照 |
| [公开预算型 Harness 的完整修复对照](public_method.md) | 公开配置复现与独立验证器重建 |
| [公开长上下文 LoRA 的量化部署与修复对照](public_adapter.md) | 现成公开权重的冻结 Harness 实测与评分器修复 |
| [部分补丁补全的 LoRA 微调](repair_completion.md) | 本项目训练样本、31B adapter 与配对评测 |
| [training_handoff.md](training_handoff.md) | bad case、数据资产、训练转换与奖励要求 |
| [history.md](history.md) | 历史实验的主要结论 |

##### 固定题集

development_set.json、confirmation_set.json、replication_set.json、remaining_acceptance_set.json保留原路径
它们是历史抽样／划分元数据，运行入口和测试依赖这些身份，不代表题目仍未见
原始patch、轨迹、JUnit、冻结协议与正式回执存放在实验归档，不随Git分发
