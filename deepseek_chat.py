"""
DeepSeek 自动提问脚本

流程：
1. 打开 https://chat.deepseek.com/sign_in
2. 点击“密码登录”，自动填入手机号和密码并点击“登录”
3. 等待登录完成（若出现验证码/滑块/短信验证，请在弹出的 Chrome 窗口里手动完成，最长等 5 分钟）
4. 定位输入框，输入提示词（来自配置文件）并点击发送按钮
5. 等待 AI 回复生成结束
6. 把提问和 AI 回复（含标题、代码块、列表等格式）写入 Markdown 文档，
   输出路径按“模型/日期”分类：<脚本目录>/DeepSeek/YYYY-MM-DD/deepseek_reply_HHMMSS.md

配置文件：同目录下的 config.ini（已被 .gitignore 忽略，不会提交到 git）
    [deepseek]
    phone = 你的手机号
    password = 你的密码
    prompt = 你想问的问题
（可从 config.example.ini 复制一份改名为 config.ini）

运行：python deepseek_chat.py
    默认是持续会话模式（等价于 --turns 0）：每轮回复保存后浏览器保持打开，
    等你触发下面的条件之一：
    - 修改 config.ini 的 prompt 为新问题 -> 在同一会话继续提问
    - 把 config.ini 的 prompt 改成 退出 / 结束 / exit / quit / q / stop
      或在脚本目录创建 stop.flag 文件 -> 不再提问，关闭浏览器并结束脚本
    - 在终端按 Ctrl+C -> 关闭浏览器并结束脚本
单轮模式（只问一次就结束）：
    python deepseek_chat.py --turns 1
固定轮数模式：
    python deepseek_chat.py --turns 2
注意：不要用无头模式，验证码需要你在弹出的 Chrome 窗口里手动完成。
"""
import argparse
import configparser
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from html.parser import HTMLParser

from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

LOGIN_URL = "https://chat.deepseek.com/sign_in"

# 配置文件与脚本放在同一目录（不受运行时当前目录影响）
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")


def load_config(path=CONFIG_FILE):
    """从 config.ini 的 [deepseek] 段读取 手机号 / 密码 / 提示词。"""
    cfg = configparser.ConfigParser(interpolation=None)   # 不用插值，避免密码含 % 时报错
    if not cfg.read(path, encoding="utf-8"):
        raise FileNotFoundError(
            f"未找到配置文件：{path}\n请复制 config.example.ini 为 config.ini，并填写 phone / password / prompt"
        )
    if not cfg.has_section("deepseek"):
        raise ValueError(f"配置文件 {path} 缺少 [deepseek] 段")
    sec = cfg["deepseek"]
    phone = sec.get("phone", "").strip()
    password = sec.get("password", "").strip()
    prompt = sec.get("prompt", "").strip()
    if not (phone and password and prompt):
        raise ValueError("config.ini 的 [deepseek] 中 phone / password / prompt 均不能为空")
    return phone, password, prompt


PHONE, PASSWORD, PROMPT = load_config()

# Markdown 输出目录：<脚本所在目录>/<模型名>/<年-月-日>/
MODEL_NAME = "DeepSeek"                                   # 按模型分类的文件夹名
OUTPUT_ROOT = os.path.dirname(os.path.abspath(__file__))  # 输出根目录（当前项目目录）
# Markdown 输出文件名：None = 自动按时间命名 deepseek_reply_HHMMSS.md
# 想固定文件名可改成 MD_FILE = "deepseek_chat.md"
MD_FILE = None
LOGIN_TIMEOUT = 300    # 等待手动登录的秒数
REPLY_TIMEOUT = 300    # 等待 AI 回复完成的秒数

# 聊天输入框：当前页面上的 textarea，placeholder 含 "DeepSeek"
# （中文界面是 "给 DeepSeek 发送消息 "，英文界面是 "Message DeepSeek"）
INPUT_CSS = "textarea[placeholder*='DeepSeek']"

# 输入区主按钮（发送/停止）图标的 path d 前缀，取自 DeepSeek 当前前端资源。
# 空闲/可发送时是向上箭头，生成中会变成圆角方块（停止）。
SEND_ICON_PREFIX = "M8.3125"
STOP_ICON_PREFIX = "M2 4.88"

# 判断主按钮当前处于哪种状态：'send' 空闲 / 'stop' 生成中 / None 没找到
JS_BUTTON_STATE = """
const btns = document.querySelectorAll('div[role="button"].ds-button--circle');
for (const b of btns) {
    const p = b.querySelector('svg path');
    const d = p ? (p.getAttribute('d') || '') : '';
    if (d.startsWith('M2 4.88')) return 'stop';
    if (d.startsWith('M8.3125')) return 'send';
}
return null;
"""

# React 受控 textarea 兜底赋值：原生 setter + input 事件
JS_SET_VALUE = """
const el = arguments[0];
const setter = Object.getOwnPropertyDescriptor(
    window.HTMLTextAreaElement.prototype, 'value'
).set;
setter.call(el, arguments[1]);
el.dispatchEvent(new Event('input', { bubbles: true }));
"""


# ==================== HTML 回复 -> Markdown ====================
# DeepSeek 的回复是渲染后的 HTML，直接取 text 会丢失标题、代码块、加粗等格式。
# 这里用一个轻量的 HTML 树解析器把常见的回复结构转回 Markdown。

class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.children = []


class _TreeBuilder(HTMLParser):
    VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base",
            "col", "embed", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_Node(tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


_BR = "\x00"
_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol",
               "li", "pre", "table", "blockquote", "hr", "section", "article",
               "main", "header", "footer", "figure", "figcaption", "details",
               "summary"}


def _classes(node):
    return (node.attrs.get("class") or "").split()


def _raw_text(node):
    if isinstance(node, str):
        return node
    return "".join(_raw_text(c) for c in node.children)


def _find(node, pred):
    if isinstance(node, str):
        return None
    if pred(node):
        return node
    for c in node.children:
        found = _find(c, pred)
        if found is not None:
            return found
    return None


def _fix_inline(text):
    text = re.sub(r"[ \t\r\n]+", " ", text)
    text = text.replace(" " + _BR + " ", _BR).replace(_BR, "  \n")
    return text.strip()


def _inline(node):
    """把行内节点渲染成 Markdown 文本。"""
    if isinstance(node, str):
        return node
    tag = node.tag
    cls = _classes(node)
    # 跳过脚本/图标/引用角标/代码块顶栏（“复制”“下载”按钮）
    if tag in ("script", "style", "svg"):
        return ""
    if "data-citation-group" in node.attrs or any(
            "md-code-block-banner" in c or "ds-markdown-cite" in c for c in cls):
        return ""
    if tag == "br":
        return _BR
    if tag == "code":
        return "`" + _raw_text(node) + "`"
    inner = "".join(_inline(c) for c in node.children)
    if tag in ("strong", "b"):
        return "**" + inner + "**" if inner.strip() else inner
    if tag in ("em", "i"):
        return "*" + inner + "*" if inner.strip() else inner
    if tag in ("del", "s"):
        return "~~" + inner + "~~" if inner.strip() else inner
    if tag == "a":
        href = node.attrs.get("href")
        text = inner.strip()
        return f"[{text}]({href})" if href and text else inner
    return inner


def _inline_children(node):
    return _fix_inline("".join(_inline(c) for c in node.children))


def _render_list(node, indent=0):
    ordered = node.tag == "ol"
    try:
        idx = int(node.attrs.get("start", 1))
    except ValueError:
        idx = 1
    lines = []
    for child in node.children:
        if isinstance(child, str):
            continue
        if child.tag != "li":
            sub = _render_blocks(child)
            if sub:
                lines.extend("  " * (indent + 1) + line for line in sub.splitlines())
            continue
        nested = [c for c in child.children
                  if isinstance(c, _Node) and c.tag in ("ul", "ol")]
        others = [c for c in child.children
                  if not (isinstance(c, _Node) and c.tag in ("ul", "ol"))]
        text = _fix_inline("".join(_inline(c) for c in others))
        marker = f"{idx}." if ordered else "-"
        lines.append("  " * indent + f"{marker} {text}".rstrip())
        idx += 1
        for nl in nested:
            lines.append(_render_list(nl, indent + 1))
    return "\n".join(lines)


def _render_table(node):
    rows = []

    def collect(n):
        if isinstance(n, str):
            return
        if n.tag == "tr":
            cells = []
            for c in n.children:
                if isinstance(c, _Node) and c.tag in ("th", "td"):
                    txt = _inline_children(c).replace("|", "\\|").replace("\n", " ")
                    cells.append(txt)
            if cells:
                rows.append(cells)
            return
        for c in n.children:
            collect(c)

    collect(node)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |",
           "| " + " | ".join(["---"] * width) + " |"]
    for r in rows[1:]:
        out.append("| " + " | ".join(r) + " |")
    return "\n".join(out)


def _render_blocks(node):
    """把块级节点渲染成 Markdown 字符串。"""
    if isinstance(node, str):
        return _fix_inline(node)
    tag = node.tag
    cls = _classes(node)

    if tag in ("script", "style", "svg"):
        return ""
    if "data-citation-group" in node.attrs or "md-code-block-banner-wrap" in cls:
        return ""

    # 代码块：<div class="md-code-block ..."><div class="...banner...">语言/按钮</div><pre>...</pre></div>
    if "md-code-block" in cls:
        pre = _find(node, lambda n: n.tag == "pre")
        lang_node = _find(node, lambda n: "d813de27" in _classes(n))
        lang = _raw_text(lang_node).strip() if lang_node else ""
        code = _raw_text(pre) if pre else ""
        code = "\n".join(line.rstrip() for line in code.strip("\n").splitlines())
        return f"```{lang}\n{code}\n```"

    if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
        text = _inline_children(node)
        return ("#" * int(tag[1]) + " " + text) if text else ""
    if tag == "p":
        return _inline_children(node)
    if tag == "pre":
        code = "\n".join(line.rstrip() for line in _raw_text(node).strip("\n").splitlines())
        return f"```\n{code}\n```"
    if tag in ("ul", "ol"):
        return _render_list(node)
    if tag == "table":
        return _render_table(node)
    if tag == "blockquote":
        inner = _render_children(node)
        return "\n".join("> " + line if line else ">" for line in inner.splitlines())
    if tag == "hr":
        return "---"

    if tag in _BLOCK_TAGS or any(
            isinstance(c, _Node) and c.tag in _BLOCK_TAGS for c in node.children):
        return _render_children(node)
    return _inline_children(node)


def _render_children(node):
    blocks = []
    for c in node.children:
        b = _render_blocks(c).strip()
        if b:
            blocks.append(b)
    return "\n\n".join(blocks)


def html_to_markdown(html):
    builder = _TreeBuilder()
    builder.feed(html or "")
    builder.close()
    return _render_children(builder.root).strip() + "\n"


def save_markdown(prompt, reply_md, page_url, suffix="", turn=None):
    now = datetime.now()
    out_dir = os.path.join(OUTPUT_ROOT, MODEL_NAME, f"{now:%Y-%m-%d}")
    os.makedirs(out_dir, exist_ok=True)   # 文件夹不存在会自动创建
    if MD_FILE:
        root, ext = os.path.splitext(MD_FILE)
        filename = f"{root}{suffix}{ext}"
    else:
        filename = f"deepseek_reply_{now:%H%M%S}{suffix}.md"
    path = os.path.join(out_dir, filename)
    content = (
        "# DeepSeek 对话记录\n\n"
        f"- 模型：{MODEL_NAME}\n"
        + (f"- 轮次：第 {turn} 轮（同一会话）\n" if turn else "")
        + f"- 时间：{now:%Y-%m-%d %H:%M:%S}\n"
        f"- 页面：{page_url}\n\n"
        "## 提问\n\n"
        f"{prompt}\n\n"
        "## AI 回复\n\n"
        f"{reply_md.strip()}\n"
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return os.path.abspath(path)


MD_CSS = "div.ds-markdown"   # 每条 AI 回答的正文容器


def input_and_send(driver, prompt):
    """在当前聊天页输入 prompt 并点击发送，返回发送前已有的回答块数量。"""
    box = WebDriverWait(driver, 15).until(EC.visibility_of_element_located((
        By.CSS_SELECTOR, INPUT_CSS
    )))
    box.click()
    # 同一会话多轮时，输入框可能残留旧文本，先清空
    if (box.get_attribute("value") or "").strip():
        driver.execute_script(JS_SET_VALUE, box, "")
    box.send_keys(prompt)
    # 校验值是否真的写入（React 受控组件偶尔需要兜底）
    if (box.get_attribute("value") or "") != prompt:
        driver.execute_script(JS_SET_VALUE, box, prompt)
    print("已输入:", box.get_attribute("value"))
    time.sleep(0.5)   # 给 React 一点时间更新按钮可用状态

    # 点击发送按钮：
    # 发送按钮不是 <button>，而是 div[role="button"]，且没有文字/aria-label，
    # 所以按 class 定位：主色 + 填充 + 圆形按钮（页面上唯一一个）。
    # 不要用 XPath 去找内部 <svg><path>：Chrome 的 XPath 在 HTML 文档里匹配不到 SVG 命名空间节点。
    send_btn = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((
        By.CSS_SELECTOR,
        "div[role='button'].ds-button--primary.ds-button--filled.ds-button--circle"
    )))
    before = len(driver.find_elements(By.CSS_SELECTOR, MD_CSS))
    send_btn.click()
    print("已点击发送按钮")
    return before


def wait_reply(driver, before):
    """等待新一轮 AI 回复生成结束，返回纯文本。"""

    def current_input_value():
        # 发送后页面会重新渲染，之前拿到的 box 可能已失效（StaleElement），所以每次重新查找
        try:
            els = driver.find_elements(By.CSS_SELECTOR, INPUT_CSS)
            return els[0].get_attribute("value") if els else None
        except Exception:
            return None

    # 先等 AI 开始回复：出现新回答块，或按钮进入“停止”状态
    start_wait = time.time()
    last_note = time.time()
    started = False
    while time.time() - start_wait < 60:
        marks_now = driver.find_elements(By.CSS_SELECTOR, MD_CSS)
        state = driver.execute_script(JS_BUTTON_STATE)
        if len(marks_now) > before or state == "stop":
            started = True
            break
        if time.time() - last_note >= 5:
            print(f"[等待 AI 开始回复 {int(time.time() - start_wait)}s] 按钮状态={state} "
                  f"输入框={current_input_value()!r}")
            last_note = time.time()
        time.sleep(0.5)
    if not started:
        raise TimeoutError(
            "60 秒内未检测到 AI 开始回复：消息可能未发送成功，或页面弹出了验证/限流提示，请查看浏览器页面"
        )
    print("AI 开始回复，等待生成结束...")

    last_text = ""
    stable_since = None
    reply_start = time.time()
    deadline = reply_start + REPLY_TIMEOUT
    finished = False
    last_note = time.time()
    while time.time() < deadline:
        marks = driver.find_elements(By.CSS_SELECTOR, MD_CSS)
        has_new = len(marks) > before
        text = marks[-1].text if has_new else ""
        state = driver.execute_script(JS_BUTTON_STATE)

        if text != last_text:
            last_text = text
            stable_since = time.time()

        # 正常结束：出现新回答内容，且按钮从“停止”变回“发送箭头”
        if has_new and text and state == "send":
            finished = True
            break
        # 兜底：识别不到按钮图标时，回答文本 8 秒不再变化就认为结束
        if has_new and text and state is None and stable_since \
                and time.time() - stable_since > 8:
            finished = True
            break

        if time.time() - last_note >= 5:
            print(f"[等待回复 {int(time.time() - reply_start)}s] 已生成 {len(text)} 字 | 按钮状态={state}")
            last_note = time.time()
        time.sleep(0.5)

    time.sleep(1.0)   # 等最后的渲染/样式稳定
    print("回复结束" if finished else "等待超时，将直接保存当前已生成的内容")
    print("回复字符数:", len(last_text))
    return last_text


# 结束当前会话的触发条件
STOP_WORDS = {"退出", "结束", "exit", "quit", "q", "stop"}
STOP_FLAG = os.path.join(os.path.dirname(CONFIG_FILE), "stop.flag")
STOP_HINT = ("修改 config.ini 的 prompt 继续提问；把 prompt 改为 退出/exit "
             "或在脚本目录创建 stop.flag 文件可结束脚本；Ctrl+C 也可结束")


def _read_raw_prompt():
    """只读取 config.ini 当前的 prompt，不做非空校验；读取失败（正在保存等）返回 None。"""
    try:
        cfg = configparser.ConfigParser(interpolation=None)
        if cfg.read(CONFIG_FILE, encoding="utf-8") and cfg.has_section("deepseek"):
            return cfg["deepseek"].get("prompt", "").strip()
    except Exception:
        pass
    return None


def wait_next_action(previous_prompt, timeout):
    """同一会话等待下一步指令。

    返回 (action, value)：
      ("ask", 新提示词) —— config.ini 的 prompt 被改成了新问题
      ("stop", 原因)    —— 触发结束条件（停止词 / stop.flag 文件）
    timeout=0 表示一直等待，不设上限。
    """
    limit = f"等待上限 {timeout} 秒" if timeout > 0 else "无时间上限，随时可结束"
    print(f"浏览器会话保持打开。{STOP_HINT}（{limit}）...")
    start = time.time()
    last_note = time.time()
    while True:
        if os.path.exists(STOP_FLAG):
            try:
                os.remove(STOP_FLAG)   # 消费掉触发文件，避免下次运行一启动就被结束
            except OSError:
                pass
            return "stop", f"检测到触发文件 {STOP_FLAG}"
        raw = _read_raw_prompt()
        if raw is not None:
            if raw.lower() in STOP_WORDS:
                return "stop", f"config.ini 的 prompt 是停止词：{raw}"
            if raw and raw != previous_prompt:
                return "ask", raw
        elapsed = time.time() - start
        if timeout > 0 and elapsed >= timeout:
            raise TimeoutError(f"等待 config.ini 出现新的 prompt 超时（{timeout} 秒）")
        if time.time() - last_note >= 15:
            print(f"[等待下一步指令 {int(elapsed)}s] {STOP_HINT}")
            last_note = time.time()
        time.sleep(1)


def safe_quit(driver):
    """安全关闭浏览器。

    Ctrl+C 期间用户可能再次按 Ctrl+C（或信号打断 quit 请求），这里吞掉中断并重试，
    仍失败则直接结束 ChromeDriver 进程，避免抛出一长串 traceback。
    """
    for _ in range(2):
        try:
            driver.quit()
            return
        except KeyboardInterrupt:
            print("\n正在关闭浏览器，请稍候（不要重复按 Ctrl+C）...")
        except Exception as e:
            msg = (str(e).splitlines() or [""])[0][:120]
            print(f"driver.quit() 失败（{type(e).__name__}: {msg}），改为强制结束 ChromeDriver 进程...")
            break
    # 兜底：直接结束 ChromeDriver 进程（它退出时通常会一并关闭它启动的 Chrome）
    try:
        proc = driver.service.process
        if proc is not None and proc.poll() is None:
            proc.kill()
            print("已强制结束 ChromeDriver 进程")
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description="DeepSeek 自动提问脚本")
    parser.add_argument(
        "--turns", type=int, default=0,
        help="提问轮数；默认 0 表示持续会话（不固定轮数，修改 config.ini 的 prompt 在同一会话继续提问，"
             "直到触发结束条件）；1 表示只问一次；N>1 表示固定问 N 轮",
    )
    parser.add_argument(
        "--wait-config-timeout", type=int, default=None,
        help="等待 config.ini 新提示词的最长秒数；0 表示一直等（默认：固定轮数时 600，--turns 0 时为 0）",
    )
    args = parser.parse_args()
    turns = max(0, args.turns)   # 0 = 持续会话，不固定轮数
    if args.wait_config_timeout is None:
        wait_timeout = 0 if turns == 0 else 600
    else:
        wait_timeout = max(0, args.wait_config_timeout)
    if PROMPT.lower() in STOP_WORDS:
        raise ValueError(
            f"config.ini 的 prompt 是停止词 {PROMPT!r}，请改成实际要问的问题（停止词用于会话中结束脚本）"
        )

    # 让 print 立即输出（PowerShell 等终端里才不会看起来像“卡住”）
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    options = webdriver.ChromeOptions()
    options.add_argument("--start-maximized")   # 窗口最大化
    # 不等图片/统计等所有子资源加载完成，DOM 就绪即可，避免个别慢资源拖到 driver.get 超时
    options.page_load_strategy = "eager"
    print("正在启动 Chrome...")
    service = None
    if os.name == "nt":
        # Windows 下终端 Ctrl+C 会发给同一控制台的所有进程，默认连 ChromeDriver 一起杀掉，
        # 导致随后 driver.quit() 连接被拒绝、浏览器残留。放进独立进程组后 Ctrl+C 只影响 Python。
        service = ChromeService(popen_kw={"creation_flags": subprocess.CREATE_NEW_PROCESS_GROUP})
    driver = webdriver.Chrome(options=options, service=service)
    try:
        print("Chrome 已启动，正在打开登录页...")
        # 网络抖动时 driver.get 可能读超时（默认 120s），重试几次
        for attempt in range(1, 4):
            try:
                driver.get(LOGIN_URL)
                break
            except Exception as e:
                print(f"打开登录页失败（第 {attempt} 次）：{type(e).__name__}: {e}")
                if attempt == 3:
                    raise
                driver.execute_script("window.stop();")
                time.sleep(3)

        # ---------- 0. 密码登录 ----------
        # 登录页按钮/输入框同样不是原生表单控件：按钮是 div[role="button"]
        pwd_tab = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((
            By.XPATH, "//div[@role='button' and normalize-space(.)='密码登录']"
        )))
        pwd_tab.click()

        phone_input = WebDriverWait(driver, 15).until(EC.visibility_of_element_located((
            By.XPATH, "//input[contains(@placeholder,'手机号')]"
        )))
        phone_input.click()
        phone_input.send_keys(PHONE)

        pwd_input = WebDriverWait(driver, 15).until(EC.visibility_of_element_located((
            By.CSS_SELECTOR, "input[type='password']"
        )))
        pwd_input.click()
        pwd_input.send_keys(PASSWORD)

        login_btn = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((
            By.XPATH,
            "//div[@role='button' and normalize-space(.)='登录'"
            " and contains(@class,'ds-button--primary')]"
        )))
        login_btn.click()
        print("已提交账号密码；如出现验证码/滑块，请在浏览器中手动完成")

        print(f"等待登录成功（最多等待 {LOGIN_TIMEOUT} 秒）...")
        # 自己轮询并每 5 秒打印一次进度，便于知道卡在哪一步
        login_start = time.time()
        last_note = time.time()
        logged_in = False
        while time.time() - login_start < LOGIN_TIMEOUT:
            if "/sign_in" not in driver.current_url:
                for el in driver.find_elements(By.CSS_SELECTOR, INPUT_CSS):
                    if el.is_displayed():
                        logged_in = True
                        break
            if logged_in:
                break
            if time.time() - last_note >= 5:
                tip = ""
                try:
                    tip = " ".join(driver.find_element(By.TAG_NAME, "body").text.split())[:120]
                except Exception:
                    pass
                print(f"[等待登录 {int(time.time() - login_start)}s] URL={driver.current_url} | 页面提示：{tip}")
                last_note = time.time()
            time.sleep(1)
        if not logged_in:
            raise TimeoutError(
                f"等待登录超时（{LOGIN_TIMEOUT} 秒）：请检查浏览器中是否需要手动完成验证码/滑块/短信验证"
            )
        print("登录成功，当前页面:", driver.current_url)
        time.sleep(1.5)   # 等聊天页渲染稳定

        # ---------- 1~4. 提问 -> 等回复 -> 保存 Markdown（可多轮，同一浏览器会话） ----------
        prompt = PROMPT
        multi = turns != 1   # 固定多轮或 --turns 0 时，文件名/文档头标注轮次
        turn = 0
        while turns == 0 or turn < turns:
            turn += 1
            label = f"第 {turn}/{turns} 轮" if turns > 0 else f"第 {turn} 轮"
            print(f"---------- {label}提问 ----------")
            before = input_and_send(driver, prompt)
            last_text = wait_reply(driver, before)

            marks = driver.find_elements(By.CSS_SELECTOR, MD_CSS)
            reply_md = ""
            if marks:
                reply_md = html_to_markdown(marks[-1].get_attribute("innerHTML"))
            if not reply_md.strip():
                reply_md = last_text
            suffix = f"_turn{turn}" if multi else ""
            md_path = save_markdown(
                prompt, reply_md, driver.current_url,
                suffix=suffix, turn=turn if multi else None,
            )
            print("Markdown 已保存:", md_path)

            # 固定轮数且已到最后一轮 -> 正常结束；否则等待下一轮指令或结束条件
            if turns > 0 and turn >= turns:
                break
            action, value = wait_next_action(prompt, wait_timeout)
            if action == "stop":
                print(f"触发结束条件（{value}），不再继续提问，正在关闭浏览器...")
                break
            prompt = value
            print("检测到新的提示词，在同一会话中继续提问:", prompt)
    except KeyboardInterrupt:
        print("\n检测到 Ctrl+C，不再继续提问，正在关闭浏览器...")
    finally:
        safe_quit(driver)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断，脚本结束")
