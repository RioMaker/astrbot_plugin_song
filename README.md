# AI 点歌（astrbot_plugin_song）

机器人可以播放已入库的翻唱成品，也可以用 Replicate 上的 RVC v2 模型在线翻唱。流程参考 [leicanxi/astrbot_plugin_deepseek_sing](https://github.com/leicanxi/astrbot_plugin_deepseek_sing)（MIT 许可）。

## 生成整首歌曲

在插件页面打开「演唱参数」，将「生成范围」设为「整首歌曲」并保存。插件会自动按原曲时长从头生成，无需填写起点和时长。切回「自选片段」时可继续使用之前保存的时间设置。

生成范围应用于 FlowBee 预生成、在线翻唱和面板试唱。FlowBee 单首上限为 10 分钟，整首模式需要完整音源。预生成的片段和整首可同时保留，整首在歌库里有标记，并在聊天中以 MP3 文件发送。 [FlowBee 网关的时长限制](https://github.com/leicanxi/sing-gateway/blob/main/src/sing_gateway/server/sing.py#L278-L283)

## 预生成歌库

在 AstrBot 管理面板打开插件页面的「预生成歌库」，填写歌名，按需补充原唱、翻唱音色和网易云歌曲 ID。可以上传现有 MP3，也可以点击「FlowBee 生成并入库」。

- 上传支持最大 10 MiB 的 MP3，服务器用 ffmpeg 校验音频。FlowBee 已生成的 MP3 也可以直接上传。
- 从页面调用 FlowBee 需要在 AstrBot 进程设置 `FLOWBEE_API_KEY`。生成使用已保存的生成范围、升降调与混音参数，费用计入 FlowBee 账户。填写网易云歌曲链接或 ID 可以指定源录音。
- 入库后发 `/点歌 歌名 [音色名]`，匹配到成品就直接发送音频，不消耗在线生成额度。歌名和原唱都可以参与匹配，同名多版本时用歌库编号选择。
- `/歌库 [关键词]` 可以查已有歌曲，再用 `/点歌 #编号` 播放指定版本。对话中也可以问机器人「歌库里有什么歌」，它会调用 `list_stored_songs`。
- 启用「仅播放已入库歌曲」后，聊天点歌未命中会提示查歌库。管理员仍可主动用 FlowBee 预生成。成品按保存时的混音播放，额外指定伴奏、和声增益需要在线翻唱。

成品和曲目索引保存在 AstrBot 数据目录 `data/plugin_data/astrbot_plugin_song/library/`，更换容器或机器时把这个目录随 AstrBot 的持久卷一起迁移。一次生成的临时音频仍在单独的 `output/` 中，按 6 小时清理。

## 在线生成流程

1. 在网易云搜索歌曲，片段模式优先选免费且截取区间内有歌词的版本，也可以用 VIP 歌曲的试听片段。整首模式选择可确认时长的完整音源。
2. 下载歌曲，按设置截取片段或使用完整音频。片段默认从第 60 秒开始截 25 秒。
3. 把音频上传到 Replicate Files，再调用 `zsxkib/realistic-voice-cloning`。这个模型会完成人声分离、RVC 换声和混音。
4. 下载生成的 MP3。整首以文件发送，片段优先以语音发送。

生成在后台进行，完成后自动发到原会话。模型冷启动时可能需要 2～4 分钟。

当前插件直接调用网易云的 `/api/search/get` 搜歌，使用 `/api/song/enhance/player/url` 取得音频地址后下载。参考插件的 FlowBee 模式由网关从网易云选歌、下载和翻唱，自托管网关默认使用 B 站，音源可以配置。参见[参考插件](https://github.com/leicanxi/astrbot_plugin_deepseek_sing/blob/main/README.md)和 [sing-gateway](https://github.com/leicanxi/sing-gateway/blob/main/README.md)。

## 权限

默认全部拒绝。只有「群白名单」里的群可以使用；私聊需要另外打开「允许私聊点歌」。在不允许的会话里，点歌指令会被静默忽略，LLM 调用唱歌工具也会被拒绝。

## 用法

- `/点歌 歌名 [音色名]`
- `/点歌 歌名 [音色名] 伴奏[±dB]`，例如 `伴奏`、`伴奏-6`。需要开启「允许用户指定伴奏」。
- `/歌库 [关键词]` 和 `/点歌 #编号`：查看及播放预生成成品。
- `/音色`：查看可用音色。
- `/点歌帮助`
- 也可以在对话中直接说「用小雪的声音唱一首晴天」，LLM 会调用 `sing_song`。如果唱错了歌，LLM 会用 `confirm_song` 列出候选让用户选。

## 配置页面

在 AstrBot 管理面板的插件详情里打开「设置与音色库」页面，可以：

- 编辑群白名单和私聊开关；
- 填写 Replicate Token（保存后不再显示）、模型、固定版本和超时，并检查连接；
- 调整片段起点和时长、升降调、跨性别变调、伴奏与和声音量；
- 设置冷却时间、每人 / 每群 / 全局的 24 小时额度，以及同时生成数；
- 浏览、搜索、筛选、添加、编辑和停用音色，并试听音色的示例音频；
- 用已保存的设置生成一段试唱。试唱会产生 Replicate 费用。

## Replicate 需要配置什么

1. 注册 Replicate 账号，并在账单设置中绑定付款方式。这个模型按运行时长计费，没有付款方式时接口会返回 402。
2. 在账户设置的 API tokens 页面创建一个 Token（以 `r8_` 开头）。把它填进配置页，或者设置 AstrBot 进程的环境变量 `REPLICATE_API_TOKEN`。
3. 模型保持默认的 `zsxkib/realistic-voice-cloning` 即可，不需要创建 Deployment。「固定版本」留空时会自动使用最新版本；如果不想受模型更新影响，可以填模型页 Versions 中的 64 位版本号。
4. 每个音色是一个 RVC v2 模型的 zip 包：
   - 链接必须是能匿名下载的 https 直链，例如 Hugging Face 的 `https://huggingface.co/用户/仓库/resolve/main/xxx.zip`。注意是 `resolve/`，不是 `blob/` 页面。
   - zip 内要有 `.pth`，最好也有 `.index`。空的 `.index` 会导致生成失败。
   - 每个音色的 zip 文件名必须不同，例如 `xiaoxue.zip`、`ayu.zip`，不要都叫 `model.zip`。模型按文件名缓存音色，文件名相同时会一直用先下载的那个。插件保存时会拒绝重复的文件名。
   - 模型文件可以执行代码，只使用可信来源。
5. 默认超时为 900 秒。超时后插件会主动取消预测，避免继续计费。

## 服务器要求

- 需要 ffmpeg，放在 PATH 中，或者安装 `imageio-ffmpeg`。
- 支持平台：aiocqhttp。

## 数据

歌库、在线生成的音频和使用记录保存在 AstrBot 数据目录的 `plugin_data/astrbot_plugin_song/` 下。只有临时生成音频参与 6 小时清理。
