# AI 点歌（astrbot_plugin_song）

机器人可以播放已入库的翻唱成品，也可以用 FlowBee 或 Replicate 在线翻唱。FlowBee 的接入方式参考 [leicanxi/astrbot_plugin_deepseek_sing](https://github.com/leicanxi/astrbot_plugin_deepseek_sing)（MIT 许可）。

## 切换生成平台

在「设置与音色库 → 在线生成 → 生成平台」选择 **FlowBee**，填入从 [FlowBee 官网](https://flowbee.top/) 获取的 API Key，然后点击「保存全部设置」。也可以由 AstrBot 进程的 `FLOWBEE_API_KEY` 环境变量提供密钥。

从音色广场复制完整音色名到「FlowBee 默认音色名」。留空时使用平台默认音色。聊天中发 `/音色` 可以获取广场地址，也可以用 `/点歌 晴天 周杰伦 | cirno` 为本次点歌指定音色。此前保存的音色名如果被截断，请重新复制并保存完整名称。[FlowBee 音色广场](https://voice-models.flowbee.top/)

歌库未命中时的在线点歌、歌曲候选和面板试唱使用已保存的平台。已有配置升级后默认沿用 Replicate。在同一位置可随时切回 Replicate，并继续使用它的 Token、模型和音色库。

## 生成整首歌曲

在插件页面打开「演唱参数」，将「生成范围」设为「整首歌曲」并保存。插件会自动按原曲时长从头生成，无需填写起点和时长。切回「自选片段」时可继续使用之前保存的时间设置。

生成范围应用于 FlowBee 预生成、在线翻唱和面板试唱。FlowBee 单首上限为 10 分钟，整首模式需要完整音源。预生成的片段和整首可同时保留，整首在歌库里有标记，并在聊天中以 MP3 文件发送。 [FlowBee 网关的时长限制](https://github.com/leicanxi/sing-gateway/blob/main/src/sing_gateway/server/sing.py#L278-L283)

## 预生成歌库

在 AstrBot 管理面板打开插件页面的「预生成歌库」，填写歌名，按需补充原唱、翻唱音色和网易云歌曲 ID。可以上传现有 MP3，也可以点击「FlowBee 生成并入库」。

- 上传支持最大 10 MiB 的 MP3，服务器用 ffmpeg 校验音频。FlowBee 已生成的 MP3 也可以直接上传。
- 「FlowBee 生成并入库」始终使用已配置的 FlowBee API Key。生成使用已保存的生成范围、升降调与混音参数，费用计入 FlowBee 账户。翻唱音色留空时使用已保存的 FlowBee 默认音色，再留空则使用平台默认音色。填写网易云歌曲链接或 ID 可以指定源录音。
- 入库后发 `/点歌 歌名 [音色名]`，匹配到成品就直接发送音频，不消耗在线生成额度。歌名和原唱都可以参与匹配，同名多版本时用歌库编号选择。
- `/歌库 [关键词]` 可以查已有歌曲，再用 `/点歌 #编号` 播放指定版本。对话中也可以问机器人「歌库里有什么歌」，它会调用 `list_stored_songs`。
- 启用「普通用户仅播放已入库歌曲」后，普通用户点歌未命中时会收到查歌库的提示。管理员仍可在线翻唱或主动用 FlowBee 预生成。成品按保存时的混音播放，额外指定伴奏、和声增益需要在线翻唱。

成品和曲目索引保存在 AstrBot 数据目录 `data/plugin_data/astrbot_plugin_song/library/`，更换容器或机器时把这个目录随 AstrBot 的持久卷一起迁移。一次生成的临时音频仍在单独的 `output/` 中，按 6 小时清理。

## 在线生成流程

**FlowBee** 由网关搜索和下载网易云音源、换声与混音。插件通过 `sing-song` 任务接口提交翻唱，轮询结果并下载 MP3。费用计入配置的 FlowBee 账户。参见[参考插件接口说明](https://github.com/leicanxi/astrbot_plugin_deepseek_sing/blob/main/README.md)和 [sing-gateway](https://github.com/leicanxi/sing-gateway/blob/main/README.md)。

**Replicate** 由插件搜索网易云、下载原曲并按设置截取。片段优先选免费且截取区间内有歌词的版本。插件将音频上传到 Replicate Files，再用 `zsxkib/realistic-voice-cloning` 完成人声分离、RVC 换声和混音。

生成在后台进行。完成后在原会话发送音频，整首以 MP3 文件发送，片段优先以语音发送。

## 权限

在「设置与音色库 → 访问控制」或插件齿轮设置中填写「管理员 QQ 号」，每项填一个 QQ 号。管理员可直接私聊使用点歌、歌库、音色和帮助指令，也可以让 AI 点歌。「开放群聊和普通私聊」关闭时，管理员私聊仍可使用。管理员在私聊和已开放的群内点歌都免冷却、每日次数和同时生成上限，也可以在线翻唱及指定伴奏、和声。

群聊通过「群白名单」开放，普通私聊通过「允许普通用户私聊点歌」开放。管理员的点歌不计入每人、每群和全局的每日额度。

## 用法

- `/点歌 歌名 [音色名]`
- `/点歌 歌名 [音色名] 伴奏[±dB]`，例如 `伴奏`、`伴奏-6`。需要开启「允许用户指定伴奏」。
- `/歌库 [关键词]` 和 `/点歌 #编号`：查看及播放预生成成品。
- `/音色`：打开 FlowBee 音色广场或查看 Replicate 音色库。
- `/点歌帮助`
- 也可以在对话中直接说「用小雪的声音唱一首晴天」，LLM 会调用 `sing_song`。如果唱错了歌，LLM 会用 `confirm_song` 列出候选让用户选。

## 配置页面

在 AstrBot 管理面板的插件详情里打开「设置与音色库」页面，可以：

- 编辑管理员 QQ 号、群白名单和普通私聊开关；
- 切换生成平台并配置对应的 API Key 或 Token，设定生成超时；
- 调整片段起点和时长、升降调、跨性别变调、伴奏与和声音量；
- 设置冷却时间、每人 / 每群 / 全局的 24 小时额度，以及同时生成数；
- 配置 FlowBee 默认音色，或管理 Replicate 音色库；
- 用已保存的平台和参数试唱，费用计入所选平台的账户。

「设置与音色库」与 AstrBot 插件列表中 `astrbot_plugin_song` 的齿轮设置共用一份配置。齿轮保存后，专页会自动读取新值。专页正在编辑时会保留草稿并提示重新读取。专页保存后，已经打开的齿轮表单可关闭后重新打开。生成平台选 Replicate 时也可以设置 FlowBee Key 和默认音色，供歌库预生成使用。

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
