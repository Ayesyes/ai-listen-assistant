# 第三方组件说明

本项目采用用户本机安装依赖和下载模型的方式。组件的许可证随各自的上游发布物提供。

- 本地语音运行时使用 `mlx-audio`。实际验证的版本为 `0.6.6`，发行包声明 MIT。 [PyPI 发布记录](https://pypi.org/project/mlx-audio/0.6.6/) · [上游 MIT 文本](https://github.com/Neywa-Labs/mlx-audio/blob/5acd9f042a15b26af8f4fcf2f9e015a9f0af926b/LICENSE)
- 语音示例使用 MLX 转换版 Qwen3-TTS 0.6B CustomVoice 8bit，固定版本为 `049ef77fe8816b536193c0c25f9a214d17921282`，模型卡声明 Apache-2.0。Serena 和 Uncle_Fu 是上游模型内置音色。 [MLX 模型卡](https://huggingface.co/mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit/blob/049ef77fe8816b536193c0c25f9a214d17921282/README.md) · [Qwen 官方模型卡](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice)
- 本项目内没有第三方模型权重、预置音色文件、参考录音或虚拟环境。上游模型卡与项目源码采用各自的许可。模型转换所用的原始提交和独立音色来源需要在随包分发前继续核验。

## 中文口播摘要

`ai_reader/spoken_summary.py` 中的篇幅档位、长度上限及按来源组织摘要的提示构建逻辑改编自 [steipete/summarize](https://github.com/steipete/summarize/tree/5a51814e1feda05913f3ce10c10fa15929458bc9/packages/core/src/prompts) 的 `summary-lengths.ts` 和 `link-summary.ts`。此处移植为 Python，调整为中文语音篇幅和带依据的结构化输出。

```text
MIT License

Copyright (c) 2026 Peter Steinberger

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```
