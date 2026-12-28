# poor_man_use_ai
find free ai and make input/output be a markdown.

## How to use

**（1）pip environment**

```
cd poor_man_use_ai
pip install selenium
```

**（2）Modify phone and password**

```
config.example.ini
```

**（3）Rename fileName**

```
mv config.example.ini config.ini
```

**（4）Start auto**

```
python deepseek_chat.py
```

---

## 详细说明

### 脚本功能

`deepseek_chat.py` 使用 Selenium 自动操作 DeepSeek 网页版：

1. 打开 `https://chat.deepseek.com/sign_in`，点击“密码登录”，自动填写手机号和密码并登录；
   如果页面出现验证码 / 滑块 / 短信验证，请在自动弹出的 Chrome 窗口里手动完成（最长等待 300 秒）。
2. 在聊天输入框输入 `config.ini` 中的 `prompt` 并点击发送。
3. 等待 AI 回复生成结束（通过输入区按钮图标从“停止”变回“发送箭头”判断）。
4. 把提问和 AI 回复（保留标题、代码块、列表、表格、加粗等格式）写入 Markdown 文档，
   输出路径按“模型 / 日期”分类：

```
<脚本目录>/DeepSeek/YYYY-MM-DD/deepseek_reply_HHMMSS.md
```

多轮提问时文件名带轮次后缀：`deepseek_reply_HHMMSS_turn1.md`、`deepseek_reply_HHMMSS_turn2.md` …

### 配置文件 `config.ini`

`config.ini` 已被 `.gitignore` 忽略，不会提交到 git，手机号和密码不会泄露到仓库。

```ini
[deepseek]
phone = 你的手机号
password = 你的密码
prompt = 你想问的问题
```

> 注意：历史提交中如果曾包含真实的 `config.ini` 内容，仅仅删除/忽略文件不会清除 git 历史，建议及时修改密码。

### 运行模式

| 命令 | 说明 |
| --- | --- |
| `python deepseek_chat.py` | 持续会话（默认，等价于 `--turns 0`）：每轮结束后保持浏览器打开，修改 `config.ini` 的 `prompt` 在同一会话继续提问，直到触发结束条件（默认不设等待时间上限） |
| `python deepseek_chat.py --turns 1` | 单轮：提问一次，保存 md 后关闭浏览器 |
| `python deepseek_chat.py --turns 2` | 固定多轮：第一轮结束后保持浏览器打开，修改 `config.ini` 的 `prompt` 后在同一会话继续提问，共 2 轮；默认等待新提示词最多 600 秒 |
| `python deepseek_chat.py --turns 0` | 持续会话，与不带参数相同 |

可选参数：

- `--wait-config-timeout <秒>`：等待 `config.ini` 新提示词的最长秒数；`0` 表示一直等待。
  默认：持续会话（`--turns 0`，含默认不带参数）时为 `0`，固定轮数（`--turns N`）时为 `600`。
- `--help`：查看参数说明。

### 同一会话持续提问 / 结束条件

在 `--turns 0`（或 `--turns N` 尚未结束）时，每保存完一轮 md，浏览器会话保持打开并轮询，等待你触发下面任一条件：

| 触发条件 | 脚本行为 |
| --- | --- |
| 修改 `config.ini` 的 `prompt` 为新问题 | 在同一浏览器会话（同一对话）里继续提问并保存下一轮 md |
| 把 `prompt` 改成停止词：`退出` / `结束` / `exit` / `quit` / `q` / `stop`（不区分大小写） | 不再提问，关闭浏览器并结束脚本 |
| 在脚本目录创建 `stop.flag` 文件（如 `touch stop.flag` 或 `New-Item stop.flag`） | 不再提问，关闭浏览器并结束脚本；触发文件会被自动删除 |
| 在终端按 `Ctrl+C` | 打印提示后关闭浏览器并结束脚本 |

启动时如果 `config.ini` 的 `prompt` 本身是停止词，脚本会报错提示修改，避免误发。

### 注意事项

- 不要使用无头模式：登录验证 / 滑块需要手动在 Chrome 窗口内完成。
- 如果日志停在 `[等待登录 xx s]`，查看后面的“页面提示”判断是否需要手动验证。
- 如果日志停在 `[等待 AI 开始回复 xx s]`，可能是消息未发送成功或页面弹出验证 / 限流提示，请查看浏览器窗口。
- 首次启动时 Selenium Manager 可能需要联网匹配/下载 ChromeDriver，如停留在“正在启动 Chrome...”请检查网络或代理。
- 输出目录、`stop.flag` 等运行时文件可按需加入 `.gitignore`。
