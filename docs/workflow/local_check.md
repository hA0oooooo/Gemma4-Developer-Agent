##### 本地检查

使用已安装官方 SDK 的 Linux 环境，在仓库根目录执行。macOS 上的数据准备和 tokenizer 检查见[训练工作流](gpu_training_guide.md)

```bash
python -m pyflakes src/*.py posttraining/*.py
python src/build_submission.py --output output/packages/review.zip
```

Lint 检查 Python 源码，打包使用官方 schema 校验并生成 ZIP。核对内部四份文本与冻结基线逐字节一致

真实补丁使用 `src/check_patch.py` 或 `posttraining/grade.py` 在独立副本复核。准备固定的源码、依赖和测试身份，先通过原版及参考补丁两个对照，记录失败、跳过、耗时和成本。[执行环境审计](../research/execution_alignment.md) · [训练评测协议](../research/training_handoff.md)
