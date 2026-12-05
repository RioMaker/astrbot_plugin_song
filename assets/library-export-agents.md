# AstrBot AI 点歌歌库归档

这个 ZIP 保存了打包时已入库的 MP3 和版本资料。每首曲目有独立目录，曲目下可以继续容纳多个整首、片段或旧版音频。

## 查阅歌曲与版本

1. 从 `manifest.json` 开始，检查 `format` 为 `astrbot-song-library`、`schema_version` 为 `1`。在 `songs` 中按歌名、备注、原唱或打包时的点歌编号查找曲目，沿 `metadata_path` 读取 `song.json`。
2. 在 `song.json` 查看原曲资料、别名和全部版本。`playback_version_id` 指向打包时主编号实际点播的版本。版本中的 `is_default` 记录是否显式设为默认。缺少显式默认时，插件优先播放整首，同类中选择版本编号最小的一版。
3. 沿版本的 `metadata_path` 读取 `version.json`，沿 `audio.path` 找到对应 MP3。所有 JSON 路径均从含 `manifest.json` 的目录起算，使用 `/` 分隔。

```text
astrbot-song-library/
  AGENTS.md
  manifest.json
  songs/
    netease-123456--示例曲目/
      song.json
      versions/
        <版本 ID>/
          version.json
          audio.mp3
```

曲目目录以曲目 ID 开头，后接便于浏览的歌名或备注。`netease-` ID 来自歌库分组保存的网易云歌曲 ID，`local-` ID 由其余分组的键派生。版本 ID 对应插件的内部引用 `#<版本 ID>`。跨次归档请按 ID 匹配，点歌编号可由管理员重新整理，路径后缀也会随显示名变化。`created_at_ns` 是 Unix 时间的纳秒数字字符串，部分旧版按现存文件时间估算。扩展读取器时沿索引解析相对路径，允许同一格式版本加入新字段。

## 原曲来源与生成资料

- `source` 保存该版本关联的网易云歌曲 ID 和曲目页，`song.json` 的 `sources` 汇总所有版本的来源。全文引用时优先使用具体版本的 `source.url`。手工上传时，链接是入库者填写的原曲关联。`source` 为 `null` 时，请把来源标为缺少记录。
- `title_from_query` 为 `true` 时，歌名来自点歌输入，仍待核实。`remark` 是歌库内的备注名。`scope` 的 `full`、`clip`、`unknown` 分别表示整首、片段和旧记录中未标注的范围。
- `generation.origin` 的 `online`、`preload`、`upload` 分别对应聊天点歌、面板生成、上传入库。`generation.provider` 保存已记录的 `flowbee` 或 `replicate` 平台。一个上传入库的版本经过重新生成后，也可能同时带有生成平台和参数。
- `generation.voice` 是该版记录的音色名。FlowBee 生成记录中的空音色可以表示由平台选音色。`generation.replicate_voice` 在数据可用时记录 RVC 音色名称、来源类型、音域和换声参数。模型文件和私有下载地址保留在原部署环境。
- `generation.parameters` 是入库时保存的生成设置。片段起点和时长用秒表示，启用 `auto_clip_start` 时，`clip_start` 是参考起点，运行时可根据歌词时间轴调整，归档保留参考值。`auto_clip_start` 和 `auto_pitch` 在启用时写入参数。`generation.mix` 是歌库另存的混音记录，伴奏与和声增益用 dB 表示。`generation.pitch_result.semitones` 是已记录的实际移调半音数，`mode` 表示自动、手动或自动分析回退。遇到旧版本缺少来源或生成资料时，请保留为未知。

## 生成流程与参考资料

- FlowBee 是当前主要的在线生成平台。插件按网易云 ID 或歌名、原唱选择音源，提交整首或指定片段的翻唱任务，轮询结果后下载成品入库。[FlowBee](https://flowbee.top/) · [sing-gateway](https://github.com/leicanxi/sing-gateway/blob/main/README.md)
- Replicate 是旧版本仍可能使用的平台。插件选择网易云音源并按需截取，上传输入音频，由模型执行人声分离、RVC 换声与混音。保存的模型及版本见 `generation.parameters` 中对应字段。[默认 Replicate 模型](https://replicate.com/zsxkib/realistic-voice-cloning)
- 自动选段依据同一网易云曲目的歌词时间轴选择演唱段，歌词不可用时使用参考起点。自动移调使用 RMVPE 分析原唱音高，再结合已配置音域选择偏移，条件不足时沿用手动偏移。[插件说明](https://github.com/RioMaker/astrbot_plugin_song) · [RMVPE ONNX 来源](https://huggingface.co/lj1995/VoiceConversionWebUI/tree/e6d0c1a17da07c33557852f9dfa2bd44cc75737d)

归档里的 MP3 是点播成品。再生成时在 AstrBot 歌库面板核对音源、音色和参数，使用目标部署中的生成账户与模型。迁移完整运行数据时，使用原部署的 AstrBot 持久卷及歌库数据目录。
