# AI 点歌（astrbot_plugin_song）

用 Replicate 上的 RVC v2 翻唱模型，让机器人用指定音色唱一段歌。流程参考 [leicanxi/astrbot_plugin_deepseek_sing](https://github.com/leicanxi/astrbot_plugin_deepseek_sing)（MIT 许可）重写，新增了群白名单、使用额度、音色库和配置页面。

## 工作流程

1. 在网易云搜索歌曲，优先选免费、且截取区间内有歌词的版本。VIP 歌曲只能用试听片段。
2. 下载歌曲，用 ffmpeg 截取片段，默认从第 60 秒开始截 25 秒。
3. 把片段上传到 Replicate Files，再调用 `zsxkib/realistic-voice-cloning`。这个模型会完成人声分离、RVC 换声和混音。
4. 下载生成的 mp3 并以语音发送。语音发送失败时改发文件。

生成在后台进行，完成后自动发到原会话。模型冷启动时可能需要 2～4 分钟。

## 权限

默认全部拒绝。只有「群白名单」里的群可以使用；私聊需要另外打开「允许私聊点歌」。在不允许的会话里，点歌指令会被静默忽略，LLM 调用唱歌工具也会被拒绝。

## 用法

- `/点歌 歌名 [音色名]`
- `/点歌 歌名 [音色名] 伴奏[±dB]`，例如 `伴奏`、`伴奏-6`。需要开启「允许用户指定伴奏」。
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

生成的音频和使用记录保存在 AstrBot 数据目录的 `plugin_data/astrbot_plugin_song/` 下，音频 6 小时后自动清理。
