"""
DeepSeek 自动提问脚本

流程：
1. 打开 https://chat.deepseek.com/sign_in
2. 点击“密码登录”，自动填入手机号和密码并点击“登录”
3. 等待登录完成（若出现验证码/滑块/短信验证，请在弹出的 Chrome 窗口里手动完成，最长等 5 分钟）
4. 定位输入框，输入提示词（来自配置文件）并点击发送按钮
5. 等待 AI 回复生成结束
6. 把提问和 AI 回复（含标题、代码块、列表等格式）写入 Markdown 文档

配置文件：同目录下的 config.ini（已被 .gitignore 忽略，不会提交到 git）
    [deepseek]
    phone = 你的手机号
    password = 你的密码
    prompt = 你想问的问题
（可从 config.example.ini 复制一份改名为 config.ini）

运行：python deepseek_chat.py
注意：不要用无头模式，验证码需要你在弹出的 Chrome 窗口里手动完成。
"""
import configparser
import os
import re
import time
from datetime import datetime
from html.parser import HTMLParser

from selenium import webdriver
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

# Markdown 输出文件名：None = 自动按时间命名 deepseek_reply_YYYYmmdd_HHMMSS.md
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


def save_markdown(prompt, reply_md, page_url):
    now = datetime.now()
    filename = MD_FILE or f"deepseek_reply_{now:%Y%m%d_%H%M%S}.md"
    content = (
        "# DeepSeek 对话记录\n\n"
        f"- 时间：{now:%Y-%m-%d %H:%M:%S}\n"
        f"- 页面：{page_url}\n\n"
        "## 提问\n\n"
        f"{prompt}\n\n"
        "## AI 回复\n\n"
        f"{reply_md.strip()}\n"
    )
    with open(filename, "w", encoding="utf-8") as f:
        f.write(content)
    return os.path.abspath(filename)


def main():
    options = webdriver.ChromeOptions()
    options.add_argument("--start-maximized")   # 窗口最大化，截图更完整
    driver = webdriver.Chrome(options=options)
    try:
        driver.get(LOGIN_URL)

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

        print("等待登录成功（最多等待 5 分钟）...")
        wait_login = WebDriverWait(driver, LOGIN_TIMEOUT, poll_frequency=1)

        def logged_in(d):
            # 已离开登录页，并且聊天输入框出现且可见
            if "/sign_in" in d.current_url:
                return False
            for el in d.find_elements(By.CSS_SELECTOR, INPUT_CSS):
                if el.is_displayed():
                    return el
            return False

        box = wait_login.until(logged_in)
        print("登录成功，当前页面:", driver.current_url)
        time.sleep(1.5)   # 等聊天页渲染稳定

        # ---------- 1. 输入问题 ----------
        box.click()
        box.send_keys(PROMPT)
        # 校验值是否真的写入（React 受控组件偶尔需要兜底）
        if (box.get_attribute("value") or "") != PROMPT:
            driver.execute_script(JS_SET_VALUE, box, PROMPT)
        print("已输入:", box.get_attribute("value"))
        time.sleep(0.5)   # 给 React 一点时间更新按钮可用状态

        # ---------- 2. 点击发送按钮 ----------
        # 注意：发送按钮不是 <button>，而是 div[role="button"]，且没有文字/aria-label，
        # 所以按 class 定位：主色 + 填充 + 圆形按钮（页面上唯一一个）。
        # 不要用 XPath 去找内部 <svg><path>：Chrome 的 XPath 在 HTML 文档里匹配不到 SVG 命名空间节点。
        send_btn = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((
            By.CSS_SELECTOR,
            "div[role='button'].ds-button--primary.ds-button--filled.ds-button--circle"
        )))
        send_btn.click()
        print("已点击发送按钮")

        # ---------- 3. 等待 AI 回复结束 ----------
        md_css = "div.ds-markdown"   # 每条 AI 回答的正文容器
        before = len(driver.find_elements(By.CSS_SELECTOR, md_css))

        # 先等 AI 开始回复：出现新回答块，或按钮进入“停止”状态
        WebDriverWait(driver, 60).until(lambda d: (
            len(d.find_elements(By.CSS_SELECTOR, md_css)) > before
            or d.execute_script(JS_BUTTON_STATE) == "stop"
        ))
        print("AI 开始回复，等待生成结束...")

        last_text = ""
        stable_since = None
        deadline = time.time() + REPLY_TIMEOUT
        finished = False
        while time.time() < deadline:
            marks = driver.find_elements(By.CSS_SELECTOR, md_css)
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

            time.sleep(0.5)

        time.sleep(1.0)   # 等最后的渲染/样式稳定
        print("回复结束" if finished else "等待超时，将直接保存当前已生成的内容")
        print("回复字符数:", len(last_text))

        # ---------- 4. 保存 Markdown 文档 ----------
        marks = driver.find_elements(By.CSS_SELECTOR, md_css)
        reply_md = ""
        if marks:
            reply_md = html_to_markdown(marks[-1].get_attribute("innerHTML"))
        if not reply_md.strip():
            reply_md = last_text
        md_path = save_markdown(PROMPT, reply_md, driver.current_url)
        print("Markdown 已保存:", md_path)
    finally:
        driver.quit()


if __name__ == "__main__":
    main()
