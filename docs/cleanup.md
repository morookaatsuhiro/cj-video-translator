# 项目清理记录

2026 年 12 月 7 日，对本机项目目录中的测试产物和过期说明进行了清理。**项目目录净减少 180.45 MiB。计入共享硬链接和新文档后，估算本机磁盘净回收 113.81 MiB。**

## 空间明细

清理前后均在项目根目录执行 `du -sx -B1 .`，包含隐藏目录、虚拟环境和 Git 历史。清理前为 18,954,579,968 字节（17.653 GiB），清理后为 18,765,365,248 字节（17.477 GiB）。下表统计删除前的分配块，1 MiB 等于 1,048,576 字节。

| 删除内容 | 项目中占用（MiB） | 随最后一个硬链接释放（MiB） |
| --- | ---: | ---: |
| RTX 验证工具的 4 个安装包 | 97.95 | 97.95 |
| Qwen TTS 独立试装环境 | 73.31 | 6.67 |
| 2 个 RTX 验证目录、2 个云端合成会话、1 组百炼对照样音 | 4.37 | 4.37 |
| 合成测试视频、Mock 离线演示包及验证文件 | 3.25 | 3.25 |
| pytest、Ruff 和 Python 缓存 | 1.32 | 1.32 |
| 仅被合成会话引用的翻译缓存 | 0.09 | 0.09 |
| 7 份过期说明及原归档目录 | 0.17 | 0.17 |
| 合计 | 180.46 | 113.82 |

共移除 2,887 个文件或符号链接，另有 537 个目录。旧 Qwen 环境中部分依赖在项目外还有硬链接，因此移除环境可以减少 73.31 MiB 项目占用，实际释放其中 6.67 MiB。表中为删除总量，页首的净值已扣除新建清理文档及索引更新占用的空间。

## 已删除的测试实例

| 位置 | 用途和判断依据 |
| --- | --- |
| `results/20261130-030517_rtx5060-audio`、`20261130-030615_rtx5060-audio` | 两次 RTX 5060 上的 Whisper 和 CosyVoice 验证，含短音频、请求、临时日志和权重核对记录。第二次测得中文转写输入 3.48 秒，中、日合成输出分别为 2.73 和 3.35 秒。 |
| `results/20261207-0115_job_8ae04012`、`20261207-1213_job_c202b181` | 运行清单中的上传名分别为“日语合成样片.mp4”和“合成日语测试.mp4”。前者验证预设和跨语言音色，后者验证百炼文件转写及说话人标注。后者导出 3 句，默认中文音轨为 24 kHz AAC。 |
| `results/bailian-tts-quality-samples/` | 百炼音质对比用的中日预设、跨语言复刻 WAV、配音视频及清单。原记录显示临时云端音色已清除。 |
| `tests/fixtures/synthetic_dialogue.mp4`、`reports/html/` | FFmpeg 生成的测试视频，以及包含同一次 Mock 运行的静态网页、媒体和报告副本。正式报告和原始图表保存在 `reports/`。 |
| `.cache/` 下的验证文件 | 清除 `e2e_zh_speech.mp4`、`bailian-ja-sample.mp4`、`filetrans-validation.json`、空日志 `bailian-quality-web.log` 和过期指针 `smoke-run`。另按预测记录的缓存键删除两次合成会话专有的 22 条翻译缓存，排除了保留会话引用的键。 |
| 本地试装环境和工具安装包 | 清除 `.cache/qwen-tts-env/`，以及 `.cache/rtx5060-tools/` 下两份 FFmpeg 压缩包、Make 的 deb 包、pyworld 的 conda 包。两套已解压的 FFmpeg/ffprobe、Make 和 pyworld 运行文件仍可使用。 |
| 测试与代码缓存 | 清除项目的 pytest、Ruff 缓存及源码、测试和 RTX 验证脚本生成的 Python 字节码。 |

两次音色验证的识别、采样率和导出结果已记入进度日志。重新生成 Mock 样片和离线页面可运行 `make smoke`。百炼两次合成会话的原始媒体已删除，重新调用云端会生成新的样音。[运行记录](../reports/progress.md)

## 历史文档摘要

7 份旧说明已合并至此。以下链接固定到清理前的 Git 提交，可查阅原始论证、数据出处和附件说明。

| 原文 | 保留的信息及现行入口 |
| --- | --- |
| [v0.1 工作规则](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/archive/AGENTS_v0.1.md)、[v0.1 阶段目标](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/archive/PHASED_GOALS_v0.1.md) | 最初计划按来源授权、切片对齐、双语审核、去重切分和基线评测推进。核心要求是记录影响译法的音画证据，并防止训练与评测数据交叉。 |
| [v0.2 工作规则](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/archive/AGENTS_v0.2.md)、[v0.2 阶段目标](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/archive/PHASED_GOALS_v0.2.md) | 后续计划将逐条人审改为自动处理，引入双路 ASR、多模态教师模型、独立验证和分桶，在授权和校准环节保留人工判断。阶段依赖与验收项已汇入[完整路线图](roadmap/README.md)。 |
| [第一轮审查](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/review_2026-11-16.md) | 单靠 ASR 文本生成参考译文，无法检验音画是否改变译法。审查提出比较文本、文本加画面、文本加声音和三者联合四种输入，再用反事实和独立评审核对证据。WMT25/26 有人工参考，可作外部评测。 |
| [第二轮审查](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/review_2026-11-16_round2.md) | 为避免把中性译法、旁人说话和诱导式问答误计为证据，补充了反事实与线索核验，加入模型资格探针和客观语调测量，并将长规则拆到[详细规范](spec/)与[配置](../configs/)。 |
| [旧 GitHub 上传清单](https://github.com/morookaatsuhiro/cj-video-translator/blob/308645e019ab29c7bb4a2aaf8a255e157f00ec29/docs/github_upload.md) | Git 保存源码、配置、测试代码、方法文档和正式评测报告。媒体、运行结果、权重、虚拟环境和密钥按[忽略规则](../.gitignore)保留在本地。旧清单中的 27 GiB 来自 11 月 25 日的 AutoDL 机器，本机尺寸见上表。 |

## 保留内容与验证

- 保留 9 个上传或摄像头任务目录，包括失败任务里的原始材料。本机回放接口列出其中 5 个已完成会话。项目的汇报 PPT、制作脚本、文献综述、正式 WMT 报告、科研图表及单元测试源码均保留。
- 当前磁盘占用主要来自 CosyVoice 环境（约 7.7 GiB）、CosyVoice 权重（约 5.3 GiB）和本地 Whisper 权重（约 3.2 GiB）。这些目录对应本地推理、回退或视觉分析能力。项目主环境和仍在使用的媒体工具也已保留。
- 在独立临时副本执行 `make check`，Ruff 检查通过，121 项测试全部通过。绘图测试有 26 条中文字体缺字警告。另执行 `make smoke`，成功重新生成合成视频、两句通过校验的 Mock 字幕及离线首页。
- 逐一比对清理前后 656 份保留文件的 SHA-256，覆盖保留会话的素材与记录、测试代码、图表、汇报文件、文献综述及本地配置。本机网页的会话列表和配置接口均返回 HTTP 200。
