# 🎬 B站视频下载器

一个基于 **Flask + 原生 HTML/JS** 的 Bilibili 视频下载工具。支持**分P选择下载**、**后台任务 + 实时进度轮询**、**登录用户收藏夹批量下载**、**多语言字幕软嵌入**、以及 **AI 原声翻译多音轨嵌入**。音视频流采用 DASH 分离下载后用 FFmpeg 无损合并（`-c copy`），不重新编码，速度快、画质无损。

---

## ✨ 功能特性

| 功能 | 说明 |
|---|---|
| 分P解析与下载 | 粘贴 BV 号或视频链接，自动列出所有分P，支持多选下载 |
| 短链接支持 | 兼容 `b23.tv` 与 `bili2233.cn`，粘贴后自动跟随重定向解析 BV 号 |
| 后台任务 + 进度轮询 | 下载在服务端子线程进行，前端每 800ms 轮询，展示阶段（视频轨 / 音频轨 / 合并 / 打包）和百分比 |
| 多任务并行 | 任意数量的下载任务可同时进行，各自独立进度卡片 |
| 收藏夹读取 | 提供登录 Cookie 后，读取该账号的所有收藏夹并批量下载其中的视频 |
| 多语言字幕嵌入 | 解析时列出所有可用字幕轨道，可多选语言，下载时以 `mov_text` 软字幕形式嵌入 MP4，播放器可切换 |
| AI 原声翻译音轨 | 探测视频支持的 AI 翻译语言（如英语、日语），可多选嵌入为独立音频轨，原声轨保持默认 |
| WBI 签名 | 自动获取并缓存 WBI 密钥，字幕、playurl、AI 翻译请求均走签名端点，避免静默降级 |
| 无损合并 | 使用 FFmpeg `-c:v copy -c:a copy` 直接封装音视频，不重新编码 |
| 断点续传 | 音视频流下载中途断线时，按已落盘字节用 Range 续传；有进展就继续，连续 6 次无进展才报错 |
| 自动清理 | 任务完成 1 小时后自动清理工作目录 |

---

## 🧱 技术栈

- **后端**：Python 3.10+、Flask、requests
- **前端**：原生 HTML / CSS / JavaScript（无构建步骤）
- **媒体处理**：FFmpeg（需系统预装并加入 `PATH`）
- **B站接口**：
  - `/x/web-interface/view` —— 稿件信息、分P列表
  - `/x/player/wbi/playurl` —— DASH 音视频流地址（原声 + AI 翻译音轨）
  - `/x/player/wbi/v2` —— 字幕轨道列表（WBI 端点）
  - `/x/v3/fav/folder/created/list-all` —— 收藏夹列表
  - `/x/v3/fav/resource/list` —— 收藏夹内容（分页）
  - `/x/web-interface/nav` —— WBI 密钥获取

---

## 📦 安装

### 1. 安装 Python 依赖

```bash
pip install flask requests
```

### 2. 安装 FFmpeg

**Windows**：从 https://ffmpeg.org/download.html 下载构建版本，解压后把 `bin` 目录加入系统 `PATH`。

**macOS**：
```bash
brew install ffmpeg
```

**Linux（Debian/Ubuntu）**：
```bash
sudo apt install ffmpeg
```

**Android（Termux）**：
```bash
pkg update && pkg upgrade -y
pkg install -y ffmpeg
```

> 如果 Termux 中运行 `ffmpeg` 报 `CANNOT LINK EXECUTABLE ... library "libjxl.so.0.13" not found`，是 ffmpeg 与本机 `libjxl` 等依赖包版本不一致。执行 `pkg update && pkg upgrade -y`，仍不行再执行 `pkg install -y --reinstall libjxl ffmpeg`；可用 `apt policy ffmpeg libjxl` 确认两者来自官方 `termux-main` 源且为最新版本。也可以用环境变量 `FFMPEG_BIN=/path/to/ffmpeg` 指定其他可用的 ffmpeg。

验证：
```bash
ffmpeg -version
```

---

## 🚀 运行

```bash
python app.py
```

浏览器打开 http://127.0.0.1:5000

> 注意：启动时使用了 `use_reloader=False`，以避免 Flask 的热重载机制打断正在运行的后台下载线程。修改代码后需手动重启服务。

---

## 🧭 使用流程

### 场景一：下载单个视频的分P

1. 在「视频链接 / BV 号」输入框粘贴以下任一形式：
   - 完整链接：`https://www.bilibili.com/video/BV1xx411c7mD/`
   - 移动端链接：`https://m.bilibili.com/video/BV1xx411c7mD.html`
   - 短链接：`https://b23.tv/xxxxx` 或 `https://bili2233.cn/xxxxx`
   - 直接 BV 号：`BV1xx411c7mD`
2. （可选）在 Cookie 输入框粘贴完整登录 Cookie。**需要 1080P 以上画质、字幕、AI 原声翻译、或读取收藏夹时必须提供。**
3. 点击「解析分 P 列表」。系统会列出所有分P，同时查询每个分P的字幕轨道和 AI 翻译语言。
4. 勾选需要下载的分P。
5. 若视频有字幕，会在「字幕语言」区域出现多选项，勾选需要的语言。
6. 若视频支持 AI 原声翻译，会在「AI 原声翻译音轨」区域出现多选项，勾选需要的翻译语言。
7. 点击「开始下载」，下方出现进度卡片。完成后点击「⬇ 下载文件」保存到本地。

### 场景二：从收藏夹批量下载

1. 在 Cookie 输入框粘贴完整登录 Cookie（**必须包含 `DedeUserID` 和有效的 `SESSDATA`**）。
2. 点击「📁 读取我的收藏夹」。系统会读取该账号所有收藏夹。
3. 从下拉框选择某个收藏夹，视频列表会加载出来。
4. 勾选想要下载的视频（可全选），点击「下载所选收藏视频」。每个视频会创建独立的下载任务，包含该视频的全部分P。
5. 在进度卡片区查看各任务进度，完成后分别下载。

> 收藏夹批量下载暂不嵌入字幕与 AI 翻译音轨；如需，请对单个视频走「场景一」流程。

---

## 🔑 如何获取 Cookie

1. 在浏览器中登录 B 站。
2. 打开开发者工具（F12）→ Network 面板 → 随便点一个 B 站请求。
3. 在请求头中复制完整的 `Cookie:` 值。
4. 关键字段：
   - `SESSDATA`：登录凭证（字幕、AI 翻译、收藏夹必需）
   - `DedeUserID`：用户 mid（读取收藏夹必需）
   - `bili_jct`：CSRF token（本工具暂不校验）

> ⚠️ Cookie 等于账号凭证，请勿分享给不可信的人。本工具在本地运行，不会外发 Cookie 到第三方服务器。

---

## 🗂 项目结构

```
bili-downloader/
├── app.py                 # Flask 后端：解析、WBI 签名、下载、任务、字幕、AI 翻译、收藏夹
├── templates/
│   └── index.html         # 前端页面：解析 / 分P选择 / 字幕多选 / AI 翻译多选 / 任务进度
├── downloads/             # 运行时自动创建，用于临时存放下载文件
└── README.md
```

---

## 🔌 API 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/api/parse` | 解析视频，返回分P列表（含字幕轨道、AI 翻译语言）。请求体：`{ input, cookies }` |
| `POST` | `/api/download` | 创建下载任务，返回 `{ task_id }`。请求体：`{ bvid, pages, all_pages, cookies, subtitle_lans, ai_trans_langs }` |
| `GET` | `/api/task/<tid>` | 查询任务状态与进度 |
| `GET` | `/api/task/<tid>/download` | 下载已完成的任务文件（mp4 或 zip） |
| `POST` | `/api/favorites` | 根据 Cookie 返回收藏夹列表。请求体：`{ cookies }` |
| `POST` | `/api/favorites/items` | 拉取收藏夹视频列表。请求体：`{ media_id, cookies }` |

### 任务状态字段说明

| 字段 | 含义 |
|---|---|
| `status` | `pending` / `running` / `done` / `error` |
| `progress` | 总进度 0–100 |
| `stage` | 当前阶段：`video` / `audio` / `merge` / `zip` |
| `stage_progress` | 当前阶段进度 0–1 |
| `current_page` | 正在处理的分P页码 |
| `completed_pages` / `total_pages` | 已完成 / 总的分P数 |
| `download_url` | 完成后可下载的 URL |

---

## 🎞 字幕处理机制

1. **解析阶段**：对每个分P调用 `/x/player/wbi/v2`（WBI 端点），取 `data.subtitle.subtitles[]`。通过 `ThreadPoolExecutor` 并发 5 路查询。
2. **重试策略**：若返回的字幕数量 ≤ 1，视为 B 站 AI 字幕尚未就绪或缓存未刷新，等待 1.5 秒后重试，最多 3 次。返回数量 > 1 时立即返回。
3. **选择阶段**：前端聚合所有分P的字幕语言，去重后以 checkbox 形式展示（默认勾选中文）。
4. **下载阶段**：
   - 对每个分P，找出用户所选语言中该分P实际拥有的字幕轨道。
   - 下载字幕 JSON（`{"body": [{"from", "to", "content"}]}`），转换为 SRT 格式。
   - 用 FFmpeg 多输入 + 多 `-map N:s` 把每路字幕作为独立轨道嵌入 MP4：
     ```
     -i video.m4s -i audio.m4s -i sub_zh.srt -i sub_en.srt
     -map 0:v -map 1:a -map 2:s -map 3:s
     -c:v copy -c:a copy -c:s mov_text
     -metadata:s:s:0 language=chi -metadata:s:s:1 language=eng
     ```
   - 某分P缺失某语言时自动跳过该语言，其它语言照常嵌入。
5. **字幕是「软字幕」**：播放器（如 VLC、PotPlayer、mpv）可开关和切换；浏览器原生 `<video>` 部分支持，通常需要额外加载 WebVTT。

---

## 🎧 AI 原声翻译机制

1. **探测阶段**：对每个分P调用 `/x/player/wbi/playurl`（不带 `cur_language`），读取响应中的 `data.language` 字段：
   ```json
   {
     "support": true,
     "items": [
       {"lang": "en", "title": "English", "subtitle_lang": "ai-en"},
       {"lang": "ja", "title": "日本語", "subtitle_lang": "ai-ja"}
     ]
   }
   ```
   注意字段名是 `lang` / `title`，而非 `key` / `name`。若 `support: false`，则视为不支持 AI 翻译，直接跳过。
2. **选择阶段**：前端聚合所有分P的翻译语言，去重后以 checkbox 展示。
3. **下载阶段**：
   - 原声流：请求不带 `cur_language` 的 `playurl`，取 `dash.audio` 中带宽最高的一条。
   - 翻译音轨：对每个选中语言单独请求 `playurl`，携带 `cur_language=<lang>`（如 `cur_language=en`），取返回的音频流。若返回的 `baseUrl` 与原声相同，说明接口未返回真正的翻译流，跳过。
   - 所有音轨用 FFmpeg 多 `-map N:a` 嵌入 MP4，原声为 `-disposition:a:0 default`，翻译音轨各带 `language=` 元数据（`eng`、`jpn` 等）。
4. **进度分配**：单分P内部分四段——视频轨 0–45%、原声 45–60%、翻译音轨均摊 60–90%、合并 90–100%。

---

## ⚠️ 已知限制

- **画质**：不提供 Cookie 时，`playurl` 通常只返回 480P/720P。1080P 及以上需要登录 Cookie。
- **字幕与 AI 翻译需要登录**：2025 年起 B 站字幕列表与 AI 翻译均要求登录态（有效 `SESSDATA`），未提供 Cookie 时可能返回空列表。
- **AI 翻译可能需要大会员**：部分 AI 翻译音轨的访问依赖大会员权限，普通账号即使视频支持也可能拿不到。
- **AI 翻译生成延迟**：新发布视频的 AI 翻译音轨可能仍在生成中，接口返回 `support: true` 但 `items` 为空是正常现象，稍后重试即可。
- **WBI 签名依赖**：若 `nav` 接口因 Cookie 问题无法返回 `wbi_img`，`api_get_wbi` 会抛错，`get_playurl_data` 会降级到非 WBI 端点。此时 AI 翻译可能无法获取。
- **任务存储在内存**：`TASKS` 是进程内字典，重启进程会丢失任务状态。多进程 / 多机部署需换成 Redis 或 SQLite。
- **收藏夹批量下载不嵌字幕与 AI 翻译**：不同视频字幕/翻译语言不一致，统一选择容易出错，因此该入口暂不提供嵌入。
- **失效稿件**：收藏夹中 `type != 2` 或 `attr != 0` 的条目（已删除、失效）会被自动过滤。
- **FFmpeg 必须可用**：未安装或不在 `PATH` 中时，合并步骤会报错。
- **短链解析超时**：`b23.tv` / `bili2233.cn` 重定向有 10 秒超时，若短链本身已失效，会返回“未识别到有效的 BV 号”提示。

---

## 🛠 可扩展方向

- 任务持久化（Redis / SQLite），支持服务重启后恢复
- 下载进度 SSE / WebSocket 推送（替代轮询）
- 收藏夹批量下载时按视频分别选择字幕与翻译语言
- 视频清晰度选择（`qn` 参数暴露到前端）
- 支持旧格式视频（`durl` 而非 `dash`）
- AI 翻译音轨与原声轨的响度归一化（`loudnorm` 滤镜）
- 字幕导出为独立 `.srt` 文件（与 MP4 并列）

---

## 📄 免责声明

本工具仅供**个人学习与离线观看**使用。请遵守 B 站用户协议与相关法律法规，不要用于批量抓取、二次分发或商业用途。下载内容的版权归原作者所有。AI 翻译与字幕功能的使用需遵守 B 站对应服务的条款。
