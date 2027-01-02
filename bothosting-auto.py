#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot-Hosting.net 自动登录 / 免费套餐续期 / 部署状态巡检（Camoucat 隐身 Firefox）

流程：
1. 打开 https://bot-hosting.net/login ，输入邮箱后点击 Continue with email；
2. 在 Password 输入框输入密码，通过 Cloudflare Turnstile 后点击 Sign in 登录；
3. 登录后检查 Dashboard 是否出现「免费套餐需要续期 / 续期 4 天」提示：
   - 有：点击续期按钮，在续期弹窗里再次通过 Turnstile，点击「续期 4 天」；
   - 无：跳过续期；
4. 读取部署列表，检查每个部署的状态（生命周期 + 实时资源状态）；
   - 对已停用 / 已停止 / 状态异常的部署，进入详情页点击 Start（启动）；
   - 续期成功或需要时，等待并轮询最新状态；
5. 把中文美化后的巡检结果以 txt 文本发送到企业微信机器人，并保存到
   screenshots/bothosting_result.txt / .json（随 Actions Artifact 上传）。

参考项目：
- https://github.com/daijro/camoucat （原 Camoufox，C++ 级指纹伪装 + myuri 拟人化输入）
- https://github.com/swimmwatch/cloakbrowser-mcp
- https://github.com/CloakHQ/CloakBrowser
  （C++ 源码级指纹修补的隐身 Chromium，humanize=True 拟人化输入）
- https://github.com/tserverjs/obsdnhost-camoufox
  （复用其 Turnstile 处理、企微分片发送、看门狗等基础设施）

说明：
- 页面语言跟随浏览器 locale，脚本尽量用 DOM 结构 / SvelteKit 数据接口判断状态，
  不依赖某一门语言的按钮文案；只有「续期 4 天」按钮在兜底时使用多语言文本匹配。
- 站点若检测到自动化续期会返回 RENEW_AUTOMATED（自动续期不被允许），脚本会如实
  在日志 / 企业微信里报告，需要手动续期。
"""

import json
import math
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

try:
    from camoucat.sync_api import Camoucat as CamoucatBrowser
except ImportError:
    try:
        # 旧包名兼容
        from camoufox.sync_api import Camoufox as CamoucatBrowser
    except ImportError:
        CamoucatBrowser = None

try:
    from cloakbrowser import launch as cloak_launch
except ImportError:
    cloak_launch = None

try:
    from seleniumbase import sb_cdp
    from seleniumbase import SB
except ImportError:
    sb_cdp = None
    SB = None

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

# 读取项目根目录的 .env（已存在于环境变量中的值优先，GitHub Actions secrets 不受影响）
ENV_FILE = Path(__file__).resolve().parent / ".env"
if load_dotenv is not None:
    load_dotenv(ENV_FILE, override=False)
elif ENV_FILE.exists():
    print(
        f"⚠️ 检测到 {ENV_FILE}，但未安装 python-dotenv，无法读取（请执行 pip install python-dotenv）",
        file=sys.stderr,
    )

# ==================== 配置项 ====================
SITE_URL = os.getenv("BOTHOSTING_SITE_URL", "https://bot-hosting.net").rstrip("/")
LOGIN_URL = os.getenv("BOTHOSTING_LOGIN_URL", f"{SITE_URL}/login")
DASHBOARD_URL = os.getenv("BOTHOSTING_DASHBOARD_URL", f"{SITE_URL}/dash")
BILLING_URL = os.getenv("BOTHOSTING_BILLING_URL", f"{SITE_URL}/dash/billings")

def _load_env_file(path: str = ".env.local") -> None:
    """从本地 .env.local 读取 KEY=VALUE（已存在的环境变量优先，不覆盖）。

    便于本地运行时填入真实账号，且该文件已在 .gitignore 中忽略，不会提交。
    """
    full = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    if not os.path.isfile(full):
        return
    try:
        with open(full, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and value and not os.getenv(key):
                    os.environ[key] = value
    except Exception as e:
        print(f"⚠️ 读取 {path} 失败: {e}")


_load_env_file()

ACCOUNT_USER = (
    os.getenv("BOTHOSTING_USER", "") or os.getenv("BOTHOSTING_EMAIL", "")
).strip()
ACCOUNT_PASS = os.getenv("BOTHOSTING_PASS", "")

# 无代理可留空 ""
PROXY_SERVER = os.getenv("PROXY_SERVER", "")
GOST_BIN = os.getenv("GOST_BIN", "").strip()
WECHAT_WEBHOOK_KEY = os.getenv("WECHAT_WEBHOOK_KEY", "")

def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


# 浏览器引擎：camoucat（默认，原 Camoufox）/ cloak（需 License Key）/ seleniumbase（免 Key 备选）
BROWSER_ENGINE = os.getenv("BROWSER_ENGINE", "camoucat").strip().lower()

# ===== Camoucat（原 Camoufox）配置 =====
# 文档：https://github.com/daijro/camoucat
# README：标准构建在「宿主 OS」上的身份最隐蔽（文字/图形/数学与真实机器一致），
# 跨 OS 身份会开启 canvas 随机化（读起来像 LibreWolf）并触发 LeakWarning。
_HOST_OS = (
    "windows" if sys.platform.startswith("win")
    else "macos" if sys.platform == "darwin"
    else "linux"
)
CAMOUCAT_OS = (os.getenv("CAMOUCAT_OS") or _HOST_OS).strip() or _HOST_OS
_CAMOUCAT_HEADLESS_RAW = os.getenv(
    "CAMOUCAT_HEADLESS",
    os.getenv("HEADLESS", "true"),
).strip().lower()
if _CAMOUCAT_HEADLESS_RAW in ("0", "false", "no"):
    CAMOUCAT_HEADLESS = False
elif _CAMOUCAT_HEADLESS_RAW in ("1", "true", "yes"):
    CAMOUCAT_HEADLESS = True
else:
    # "virtual" / "virtual-gpu"：Linux 私有虚拟显示上的有头浏览器
    CAMOUCAT_HEADLESS = _CAMOUCAT_HEADLESS_RAW
# canvas_noise：默认 None（宿主 OS + 未指定 GPU 时保持 stock Firefox，不开启噪声）；
# 跨 OS 时 Camoucat 会自动开启
_CAMOUCAT_NOISE_RAW = os.getenv("CAMOUCAT_CANVAS_NOISE", "").strip().lower()
CAMOUCAT_CANVAS_NOISE = None if _CAMOUCAT_NOISE_RAW == "" else _CAMOUCAT_NOISE_RAW in ("1", "true", "yes")
# 驱动侧拟人化输入（myuri）：True 或 dict（settings / seed）
CAMOUCAT_HUMANIZE = os.getenv("CAMOUCAT_HUMANIZE", "true").strip().lower() not in (
    "0", "false", "no"
)
# 关闭 COOP，便于点击 Turnstile 这类跨域 iframe 里的元素
CAMOUCAT_DISABLE_COOP = os.getenv("CAMOUCAT_DISABLE_COOP", "true").strip().lower() not in (
    "0", "false", "no"
)
# 允许 page.evaluate("mw:...") 在页面世界执行（读取 window.turnstile 等）
CAMOUCAT_MAIN_WORLD_EVAL = os.getenv("CAMOUCAT_MAIN_WORLD_EVAL", "true").strip().lower() not in (
    "0", "false", "no"
)
# 跨 OS 身份需要 i_know_what_im_doing=True（README：另一个 OS 的身份会提示泄漏风险）
CAMOUCAT_I_KNOW = os.getenv("CAMOUCAT_I_KNOW", "true").strip().lower() not in (
    "0", "false", "no"
)
# 是否允许按代理出口 IP 自动匹配时区/语言/WebRTC
CAMOUCAT_GEOIP = os.getenv("CAMOUCAT_GEOIP", "true").strip().lower() not in (
    "0", "false", "no"
)

# ===== CloakBrowser 配置 =====
# 需要免费 License Key：https://cloakbrowser.dev/free （也可写入 .env 的 CLOAKBROWSER_LICENSE_KEY）
CLOAKBROWSER_LICENSE_KEY = os.getenv("CLOAKBROWSER_LICENSE_KEY", "").strip()
_HEADLESS_RAW = os.getenv(
    "BROWSER_HEADLESS", os.getenv("HEADLESS", "false")
).strip().lower()
BROWSER_HEADLESS = _HEADLESS_RAW in ("1", "true", "yes", "headless")
BROWSER_USE_XVFB = os.getenv(
    "BROWSER_USE_XVFB",
    "true" if sys.platform.startswith("linux") else "false",
).strip().lower() not in ("0", "false", "no")
# 浏览器语言（兼容旧的 CAMOUFOX_LOCALE 配置）
BROWSER_LOCALE = os.getenv("BROWSER_LOCALE", os.getenv("CAMOUFOX_LOCALE", "zh-CN"))
BROWSER_TIMEZONE = os.getenv("BROWSER_TIMEZONE", "Asia/Shanghai")
# CloakBrowser 内置 humanize：拟人化鼠标曲线、键盘节奏、滚动行为
CLOAK_HUMANIZE = os.getenv("CLOAK_HUMANIZE", "true").strip().lower() not in (
    "0", "false", "no"
)
CLOAK_HUMAN_PRESET = os.getenv("CLOAK_HUMAN_PRESET", "careful").strip() or "careful"
CLOAK_GEOIP = bool(PROXY_SERVER) and os.getenv(
    "CLOAK_GEOIP", "true"
).strip().lower() not in ("0", "false", "no")
# SeleniumBase 兜底引擎可选的系统 Chrome 路径（需配合住宅代理解决 IP 风控）
BROWSER_EXECUTABLE = os.getenv("BROWSER_EXECUTABLE", "").strip()
# SeleniumBase 使用 UC Mode（undetected-chromedriver 断连重连）后再转 CDP
BROWSER_UC_MODE = os.getenv("BROWSER_UC_MODE", "true").strip().lower() not in (
    "0", "false", "no"
)
# 隔离网络命名空间：NAS/Docker 主机 veth 频繁变动会让 Chrome 把请求判为
# ERR_NETWORK_CHANGED，开启后在独立 netns（slirp4netns）里运行可避免。
NETNS_ISOLATE = os.getenv("NETNS_ISOLATE", "auto").strip().lower()
# 无全局 IPv6 时，把 Cloudflare Turnstile 挑战域名强制解析到 IPv4（否则会 ERR_ADDRESS_UNREACHABLE）
CLOUDFLARE_IPV4 = os.getenv("CLOUDFLARE_IPV4", "104.18.95.41").strip()


def _ipv6_global_available() -> bool:
    """检查是否存在非 link-local 的全局 IPv6 地址。"""
    try:
        with open("/proc/net/if_inet6", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[3] == "00":
                    return True
    except Exception:
        return False
    return False


def _cloudflare_host_resolver_rule() -> str:
    """无 IPv6 时，强制 *.challenges.cloudflare.com 走 Cloudflare IPv4。"""
    if _ipv6_global_available() or not CLOUDFLARE_IPV4:
        return ""
    return f"--host-resolver-rules=MAP *.challenges.cloudflare.com {CLOUDFLARE_IPV4}"


def _reexec_in_isolated_netns() -> None:
    """在 Linux 上把自身放进独立网络命名空间（unshare -Urn + slirp4netns）运行。

    只在 NETNS_ISOLATE=auto/true 且系统有 unshare/slirp4netns 时启用；
    子进程通过 BOTHOSTING_IN_NETNS=1 标记，避免递归。
    """
    if not sys.platform.startswith("linux"):
        return
    if os.getenv("BOTHOSTING_IN_NETNS") == "1":
        return
    if NETNS_ISOLATE in ("0", "false", "no"):
        return
    unshare = shutil.which("unshare")
    slirp = shutil.which("slirp4netns")
    ip_bin = shutil.which("ip")
    if not (unshare and slirp and ip_bin):
        if NETNS_ISOLATE in ("1", "true", "yes"):
            print("⚠️ NETNS_ISOLATE 已开启，但缺少 unshare/slirp4netns/ip，跳过隔离")
        return
    import tempfile

    pidfile = os.path.join(tempfile.gettempdir(), f"bothosting_netns_{os.getpid()}.pid")
    try:
        if os.path.exists(pidfile):
            os.remove(pidfile)
    except Exception:
        pass

    env = dict(os.environ)
    env["BOTHOSTING_IN_NETNS"] = "1"
    inner = (
        f'echo $$ > "{pidfile}"; {ip_bin} link set lo up 2>/dev/null; '
        f'sleep 0.2; exec "$@"'
    )
    cmd = [unshare, "-Urn", "sh", "-c", inner, "_", sys.executable] + sys.argv
    print("🛡️ 使用独立网络命名空间（slirp4netns）运行，避免宿主 veth 变动触发 ERR_NETWORK_CHANGED…")
    child = subprocess.Popen(cmd, env=env)
    slirp_proc = None
    try:
        ns_pid = ""
        for _ in range(100):
            if os.path.exists(pidfile):
                try:
                    with open(pidfile, "r", encoding="utf-8") as f:
                        ns_pid = f.read().strip()
                except Exception:
                    ns_pid = ""
                if ns_pid:
                    break
            if child.poll() is not None:
                break
            time.sleep(0.1)
        if not ns_pid:
            # unshare 未能创建命名空间（例如 GitHub Actions/容器禁止非特权 user namespace），
            # 子进程还没有执行任何业务逻辑（写 pidfile 是它的第一条命令），
            # 此时直接在当前网络继续运行，避免整个流程以非零状态退出。
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except Exception:
                    child.kill()
            print(
                "⚠️ 无法创建隔离网络命名空间（系统可能禁止非特权 user namespace），"
                "自动回退到当前网络运行"
            )
            return
        slirp_proc = subprocess.Popen(
            [slirp, "--configure", "--mtu=65520", ns_pid, "tap0"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        rc = child.wait()
    finally:
        if slirp_proc is not None:
            try:
                slirp_proc.terminate()
            except Exception:
                pass
        try:
            if os.path.exists(pidfile):
                os.remove(pidfile)
        except Exception:
            pass
    sys.exit(rc)


def proxy_needs_gost(proxy: str) -> bool:
    """socks5+wss:// / socks5+ws:// 等 gost 节点串需要先转成本地 SOCKS5 端口。"""
    return bool(re.match(r"^[a-z0-9+_-]+\+(wss?|tls|mtls|quic)://", (proxy or "").strip(), re.I))


def start_gost_proxy(node: str):
    """用 gost 把节点串转成本地 socks5 端口，返回 (本地代理URL, 进程)。"""
    gost = GOST_BIN if (GOST_BIN and os.path.isfile(GOST_BIN)) else shutil.which("gost")
    if not gost:
        raise RuntimeError("代理需要 gost 转换但未找到 gost，请安装或设置 GOST_BIN")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    listen = f"socks5://127.0.0.1:{port}"
    cmd = [gost, "-L", listen, "-F", node]
    print(f"🌉 启动 gost 本地代理: {listen} -> {node.split('://')[0]}://...")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(20):
        time.sleep(0.25)
        if proc.poll() is not None:
            out = (proc.stdout.read() if proc.stdout else "")[-1000:]
            raise RuntimeError(f"gost 启动失败: {out}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                print(f"✅ gost 本地 SOCKS5 就绪: {listen}")
                return f"socks5://127.0.0.1:{port}", proc
        except OSError:
            pass
    proc.terminate()
    raise RuntimeError("gost 本地端口未能就绪")


def stop_gost_proxy(proc) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    except Exception:
        pass

# 人类化输入速度：默认每个字符 80~220ms，并随机出现 0.18~0.45s 的思考停顿
HUMAN_TYPE_MIN_DELAY = _env_float("HUMAN_TYPE_MIN_DELAY", 0.08)
HUMAN_TYPE_MAX_DELAY = _env_float("HUMAN_TYPE_MAX_DELAY", 0.22)
HUMAN_TYPE_PAUSE_RATE = _env_float("HUMAN_TYPE_PAUSE_RATE", 0.10)
if HUMAN_TYPE_MAX_DELAY < HUMAN_TYPE_MIN_DELAY:
    HUMAN_TYPE_MAX_DELAY = HUMAN_TYPE_MIN_DELAY

VIDEO_DIR = "./videos"
SCREENSHOT_DIR = "./screenshots"
os.makedirs(VIDEO_DIR, exist_ok=True)
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

# 录屏总开关：ffmpeg 不可用时会自动置 False（避免 Playwright 建 page 时直接崩溃）
ENABLE_VIDEO = os.getenv("ENABLE_VIDEO", "true").lower() not in ("0", "false", "no")
# 可选：显式指定支持 x11grab 的 ffmpeg 路径（留空则用系统 ffmpeg）
VIDEO_FFMPEG = os.getenv("VIDEO_FFMPEG", "").strip()

# 最多处理多少个部署
MAX_DEPLOYMENTS = int(os.getenv("MAX_DEPLOYMENTS", "10") or "10")
# 点击启动后等待状态变化的最长时间（秒）
START_WAIT_SECONDS = int(os.getenv("START_WAIT_SECONDS", "45") or "45")
# Turnstile 验证等待时间（秒）
TURNSTILE_TIMEOUT = int(os.getenv("TURNSTILE_TIMEOUT", "90") or "90")
# 看门狗硬超时（秒）
WATCHDOG_SECONDS = int(os.getenv("WATCHDOG_SECONDS", "900") or "900")
# 登录最多尝试次数（Turnstile 失败 / 页面加载超时时会清 Cookie、刷新登录页重试）
LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", "4") or "4")

# 运行过程中捕获到的浏览器原生弹窗文案（如 confirm/alert），用于诊断与通知
DIALOG_MESSAGES = []

# SeleniumBase 引擎的控制对象（主流程启动后赋值，用于系统级点击 Turnstile）
SB_CONTROL = None


# ==================== 文案匹配（多语言兜底） ====================
def norm_label(text: str) -> str:
    """按钮文案归一化：NBSP 变普通空格、压缩空白、大小写不敏感。"""
    return " ".join((text or "").replace("\u00a0", " ").split()).casefold()


# 站点里「续期 4 天」按钮的各语言文案（来自 bot-hosting.net 前端翻译资源）
RENEW4_LABELS = {
    norm_label(x)
    for x in [
        "Renew for 4 days",
        "Renouveler pour 4 jours",
        "Für 4 Tage verlängern",
        "التجديد لمدة 4 أيام",
        "جدّد لمدة 4 أيام",
        "Renovar por 4 días",
        "4 दिन के लिए रिन्यू करें",
        "4 দিনের জন্য রিনিউ করুন",
        "ต่ออายุ 4 วัน",
        "Reînnoiește pentru 4 zile",
        "Rinnova per 4 giorni",
        "Verleng voor 4 dagen",
        "Odnów na 4 dni",
        "4日間更新",
        "Forny i 4 dage",
        "Renovar por 4 dias",
        "4 gün için yenile",
        "Продлить на 4 дня",
        "4일 연장하기",
        "续期 4 天",
        "續期 4 天",
        "Gia hạn thêm 4 ngày",
        "Förnya i 4 dagar",
        "Forny i 4 dager",
        "Prodloužit o 4 dny",
        "I-renew nang 4 na araw",
        "បន្តសុពលភាពសម្រាប់ 4 ថ្ងៃ",
    ]
}

# 续期提示 / 续期相关按钮的宽松匹配（多语言兜底）
RENEW_TEXT_RE = re.compile(
    r"renew|续期|续费|續期|續費|renouvel|verläng|renov|rinnov|verleng|odnów|"
    r"更新|갱신|продл|yenile|gia hạn|ต่ออายุ|forny|förnya|prodlouž|تجديد|جدّد",
    re.I,
)

# 状态标签映射（仅当 API / SvelteKit 数据都拿不到时才使用）
STATUS_LABEL_HINTS = {
    "running": ["running", "运行中", "運行中", "en ligne", "läuft", "en ejecución", "in esecuzione", "activo"],
    "starting": ["starting", "启动中", "啟動中", "démarrage", "startet", "iniciando", "avvio"],
    "stopping": ["stopping", "停止中", "arrêt", "wird gestoppt", "deteniendo", "arresto"],
    "installing": ["installing", "安装中", "安裝中", "installation", "wird installiert"],
    "stopped": ["stopped", "已停止", "arrêté", "gestoppt", "detenido", "fermo"],
    "suspended": [
        "suspended",
        "已停用",
        "suspendu",
        "suspendiert",
        "suspendido",
        "sospeso",
        "opgeschort",
        "zawieszone",
        "suspenso",
        "suspensa",
        "askıya alındı",
        "приостановлено",
        "정지됨",
        "bị đình chỉ",
        "spärrad",
        "sperret",
        "pozastaveno",
    ],
}

STATUS_ZH = {
    "running": "运行中",
    "starting": "启动中",
    "stopping": "停止中",
    "installing": "安装中",
    "stopped": "已停止",
    "suspended": "已停用",
    "unknown": "未知",
}

# 启动按钮文案（当停用状态存在多个可用按钮时的辅助匹配）
START_LABEL_HINTS = re.compile(
    r"start|启动|啟動|起動|démarr|starten|iniciar|avvi|start|uruchom|starta|"
    r"запуст|시작|bắt đầu|เริ่ม|mulai|ابدأ|start",
    re.I,
)


def infer_status_from_label(label: str) -> str:
    raw = norm_label(label)
    if not raw:
        return "unknown"
    for key, labels in STATUS_LABEL_HINTS.items():
        for item in labels:
            item_n = norm_label(item)
            if raw == item_n or item_n in raw:
                return key
    return "unknown"


# ==================== 通用工具 ====================
def get_beijing_time_str() -> str:
    """获取当前北京时间 (UTC+8) 格式化字符串"""
    beijing_tz = timezone(timedelta(hours=8))
    return datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S")


def normalize_url(url: str) -> str:
    """去掉锚点、查询串与末尾斜杠，便于比较 URL。"""
    if not url:
        return ""
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/")


def normalize_text(text: str) -> str:
    return " ".join((text or "").replace("\u00a0", " ").split())


def shot(page, name: str):
    path = os.path.join(SCREENSHOT_DIR, f"{name}.png")
    try:
        page.screenshot(path=path, full_page=False)
        print(f"📷 截图已保存: {path}")
    except Exception as e:
        print(f"⚠️ 截图失败 {name}: {e}")


def body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:
        try:
            return page.content()
        except Exception:
            return ""


def goto_with_retry(
    page,
    url: str,
    wait_until: str = "domcontentloaded",
    timeout: int = 60000,
    attempts: int = 3,
):
    """真实 Chrome 首次导航偶发 ERR_NETWORK_CHANGED，失败时短暂等待并重试。"""
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return page.goto(url, wait_until=wait_until, timeout=timeout)
        except Exception as e:
            last_exc = e
            msg = str(e)
            retryable = any(
                x in msg
                for x in (
                    "ERR_NETWORK_CHANGED",
                    "ERR_CONNECTION",
                    "ERR_TIMED_OUT",
                    "Timeout",
                )
            )
            if not retryable or attempt >= attempts:
                raise
            print(
                f"  ⚠️ 打开页面失败（第 {attempt}/{attempts} 次）: "
                f"{msg.splitlines()[0] if msg else e}"
            )
            if "ERR_NETWORK_CHANGED" in msg and SB_CONTROL is not None:
                try:
                    SB_CONTROL.get(url)
                    try:
                        page.wait_for_timeout(500)
                    except Exception:
                        pass
                    return None
                except Exception as sb_e:
                    print(f"  ℹ️ SeleniumBase 兜底导航也失败: {sb_e}")
            try:
                page.wait_for_timeout(1500)
            except Exception:
                time.sleep(1.5)
    raise last_exc


def parse_datetime_utc(value):
    """把 ISO 时间 / 数字时间戳转成带 UTC 时区的 datetime。"""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            sec = float(value)
            if sec > 1e12:  # 毫秒
                sec /= 1000.0
            return datetime.fromtimestamp(sec, tz=timezone.utc)
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def hours_until(value):
    """距离指定时间还有多少小时（负数表示已过期）；解析失败返回 None。"""
    dt = parse_datetime_utc(value)
    if dt is None:
        return None
    return (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0


def is_auto_renew_blocked(text: str) -> bool:
    """识别站点“不允许自动续期 / Automatic renewals are not allowed”的提示。"""
    if not text:
        return False
    return bool(
        re.search(
            r"automatic renew|auto[ -]?renew|自动续期|自動續期|不允许自动|不允許自動|"
            r"automatisch.*verleng|automatische.*verl|renouvel.*automat|"
            r"renovaci[oó]n.*autom|renov.*autom|rinnovi automatici|automatyczne odnawianie|"
            r"продление.*автомат|автоматическ|자동 갱신|otomatik yenileme|"
            r"gia hạn tự động|อัตโนมัติ|automatisk|自動更新",
            text,
            re.I,
        )
    )


def fmt_datetime_beijing(value) -> str:
    """把 ISO 时间 / 数字时间戳格式化为北京时间字符串。"""
    dt = parse_datetime_utc(value)
    if dt is None:
        return "-" if value is None or value == "" else str(value)
    return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def fmt_bytes(n) -> str:
    try:
        n = float(n)
    except Exception:
        return "-"
    if n < 0:
        return "-"
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while n >= 1024 and idx < len(units) - 1:
        n /= 1024.0
        idx += 1
    return f"{n:.0f} {units[idx]}" if idx <= 2 else f"{n:.2f} {units[idx]}"


def fmt_uptime_ms(ms) -> str:
    try:
        seconds = float(ms) / 1000.0
    except Exception:
        return "-"
    if seconds <= 0:
        return "-"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days} 天 {hours} 小时"
    if hours > 0:
        return f"{hours} 小时 {minutes} 分钟"
    if minutes > 0:
        return f"{minutes} 分钟"
    return f"{secs} 秒"


# ==================== devalue / SvelteKit __data.json 解码 ====================
def decode_devalue(values):
    """解码 devalue 扁平化数组（SvelteKit 的 __data.json 数据）。"""
    if not isinstance(values, list) or not values:
        return values
    cache = {}
    neg = {
        -1: None,             # undefined
        -2: None,             # hole
        -3: float("nan"),
        -4: float("inf"),
        -5: float("-inf"),
        -6: -0.0,
        -7: None,             # sparse
    }

    def hydrate(index):
        if isinstance(index, bool):
            return index
        if isinstance(index, int) and index < 0:
            return neg.get(index)
        if not isinstance(index, int):
            return index
        if index in cache:
            return cache[index]
        if index >= len(values):
            return None
        val = values[index]
        if isinstance(val, dict):
            obj = {}
            cache[index] = obj
            for k, v in val.items():
                if isinstance(v, int) and not isinstance(v, bool):
                    obj[k] = hydrate(v)
                else:
                    obj[k] = v
            return obj
        if isinstance(val, list):
            if val and isinstance(val[0], str):
                tag = val[0]
                if tag == "Date":
                    cache[index] = val[1]
                    return val[1]
                if tag == "null":
                    obj = {}
                    cache[index] = obj
                    for i in range(1, len(val), 2):
                        v = val[i + 1] if i + 1 < len(val) else None
                        obj[str(val[i])] = hydrate(v) if isinstance(v, int) and not isinstance(v, bool) else v
                    return obj
                if tag == "Set":
                    out = []
                    cache[index] = out
                    for v in val[1:]:
                        out.append(hydrate(v) if isinstance(v, int) and not isinstance(v, bool) else v)
                    return out
                if tag == "Map":
                    out = []
                    cache[index] = out
                    for i in range(1, len(val), 2):
                        if i + 1 >= len(val):
                            break
                        k = val[i]
                        v = val[i + 1]
                        out.append([
                            hydrate(k) if isinstance(k, int) and not isinstance(k, bool) else k,
                            hydrate(v) if isinstance(v, int) and not isinstance(v, bool) else v,
                        ])
                    return out
                if tag == "RegExp":
                    cache[index] = f"/{val[1] if len(val) > 1 else ''}/{val[2] if len(val) > 2 else ''}"
                    return cache[index]
                if tag == "Object":
                    wrapped = hydrate(val[1]) if len(val) > 1 and isinstance(val[1], int) else (val[1] if len(val) > 1 else None)
                    cache[index] = wrapped
                    return wrapped
                if tag in (
                    "BigInt",
                    "URL",
                    "URLSearchParams",
                    "Temporal.Duration",
                    "Temporal.Instant",
                    "Temporal.PlainDate",
                    "Temporal.PlainTime",
                    "Temporal.PlainDateTime",
                    "Temporal.PlainMonthDay",
                    "Temporal.PlainYearMonth",
                    "Temporal.ZonedDateTime",
                ):
                    cache[index] = val[1] if len(val) > 1 else None
                    return cache[index]
                # 未知的特殊类型：按普通数组处理
            out = []
            cache[index] = out
            for v in val:
                out.append(hydrate(v) if isinstance(v, int) and not isinstance(v, bool) else v)
            return out
        cache[index] = val
        return val

    return hydrate(0)


def parse_sveltekit_data(text: str) -> dict:
    """解析 SvelteKit __data.json 响应（单 JSON 或 NDJSON 流）。"""
    docs = []
    text = (text or "").strip()
    if not text:
        return {"nodes": [], "chunks": [], "docs": []}
    try:
        docs = [json.loads(text)]
    except Exception:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                docs.append(json.loads(line))
            except Exception:
                continue

    nodes = []
    chunks = []
    redirect = None
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        typ = doc.get("type")
        if typ == "data" or "nodes" in doc:
            if isinstance(doc.get("nodes"), list):
                nodes = doc["nodes"]
        elif typ == "chunk":
            chunks.append(doc)
        elif typ == "redirect":
            redirect = doc.get("location")
        elif typ == "error":
            redirect = None

    decoded_nodes = []
    for node in nodes:
        if not isinstance(node, dict):
            decoded_nodes.append(node)
            continue
        if node.get("type") == "data" and isinstance(node.get("data"), list):
            try:
                decoded_nodes.append(decode_devalue(node["data"]))
            except Exception as e:
                print(f"  ⚠️ 解码 node 数据失败: {e}")
                decoded_nodes.append(None)
        else:
            decoded_nodes.append(node)

    return {"nodes": decoded_nodes, "chunks": chunks, "docs": docs, "redirect": redirect}


def fetch_sveltekit_data(page, path: str) -> dict:
    """在页面上下文里携带会话 Cookie 请求 SvelteKit 数据接口。"""
    clean = (path or "/").strip()
    if not clean.startswith("/"):
        clean = "/" + clean
    clean = clean.rstrip("/") or "/"
    url = f"{clean}/__data.json"

    try:
        resp = page.evaluate(
            """async (url) => {
                try {
                    const r = await fetch(url, {
                        method: 'GET',
                        cache: 'no-store',
                        headers: { 'accept': 'application/json' },
                        credentials: 'same-origin'
                    });
                    return { ok: r.ok, status: r.status, text: await r.text(), url: r.url };
                } catch (e) {
                    return { ok: false, status: 0, text: '', error: String(e) };
                }
            }""",
            url,
        )
    except Exception as e:
        print(f"  ⚠️ 请求 {url} 失败: {e}")
        return {"ok": False, "nodes": [], "chunks": [], "docs": [], "error": str(e)}

    if not resp.get("ok"):
        return {
            "ok": False,
            "status": resp.get("status"),
            "nodes": [],
            "chunks": [],
            "docs": [],
            "error": resp.get("error") or f"HTTP {resp.get('status')}",
        }
    parsed = parse_sveltekit_data(resp.get("text") or "")
    parsed["ok"] = True
    parsed["status"] = resp.get("status")
    parsed["url"] = resp.get("url")
    return parsed


def walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_dicts(v)


def find_dashboard_payload(decoded: dict):
    """在 __data.json 的解码结果里寻找含 subscription + deployments 的页面数据。"""
    for node in decoded.get("nodes", []):
        for d in walk_dicts(node):
            if isinstance(d.get("deployments"), list) and isinstance(d.get("subscription"), dict):
                return d
    # 宽松兜底：只要求同时含 deployments 与 accountTier 相关字段
    for node in decoded.get("nodes", []):
        for d in walk_dicts(node):
            if isinstance(d.get("deployments"), list) and any(
                k in d for k in ("subscription", "projects", "defaultProjectId")
            ):
                return d
    return None


def find_subscription(decoded: dict):
    for node in decoded.get("nodes", []):
        for d in walk_dicts(node):
            if "accountTier" in d and "status" in d:
                return d
    return None


def find_deployment_info(decoded: dict, dep_id: str):
    """在详情页数据里寻找某个部署的详细信息（含 lifecycleState）。"""
    target = str(dep_id)
    for node in decoded.get("nodes", []):
        for d in walk_dicts(node):
            if str(d.get("id")) == target and "lifecycleState" in d:
                return d
    for node in decoded.get("nodes", []):
        for d in walk_dicts(node):
            if isinstance(d.get("deployment"), dict):
                dep = d["deployment"]
                if str(dep.get("id")) == target:
                    return dep
    return None


def find_resources_in_data(decoded: dict):
    for node in decoded.get("nodes", []):
        for d in walk_dicts(node):
            if isinstance(d.get("resources"), dict) and "state" in d["resources"]:
                return d["resources"]
    return None


# ==================== 页面数据抓取 JS ====================
SCRAPE_DASHBOARD_JS = r"""
() => {
  const norm = (s) => (s || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  const rawText = (el) => {
    if (!el) return '';
    try { return el.innerText || el.textContent || ''; } catch (e) { return ''; }
  };
  const out = { deployments: [], body_text: '', url: location.href, title: document.title };
  const rows = [];
  document.querySelectorAll('table.ptable.rows.deps tbody tr, table.deps tbody tr').forEach(tr => rows.push(tr));
  if (!rows.length) {
    document.querySelectorAll('tr').forEach(tr => {
      if (tr.querySelector('a[href*="/dash/deployments/"]')) rows.push(tr);
    });
  }
  const seen = new Set();
  for (const tr of rows) {
    const link = tr.querySelector('a[href*="/dash/deployments/"]');
    if (!link) continue;
    const href = link.getAttribute('href') || '';
    const m = href.match(/\/dash\/deployments\/([^/?#]+)/);
    const id = m ? decodeURIComponent(m[1]) : '';
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const nameEl = link.querySelector('.nm-n, .n1, .nm, .name');
    const subEl = link.querySelector('.nm-s, .n2');
    const statusEl = tr.querySelector('.status');
    const cells = Array.from(tr.querySelectorAll('td')).map(td => norm(rawText(td)));
    let name = norm(rawText(nameEl));
    if (!name) {
      const lines = rawText(link).split(/\r?\n/).map(norm).filter(Boolean);
      name = lines[0] || '';
    }
    let subtitle = norm(rawText(subEl));
    if (!subtitle) {
      const lines = rawText(link).split(/\r?\n/).map(norm).filter(Boolean);
      if (lines.length > 1) subtitle = lines.slice(1).join(' ');
    }
    out.deployments.push({
      id,
      href,
      name,
      subtitle,
      status_label: norm(rawText(statusEl) || cells[1] || ''),
      status_class: statusEl ? String(statusEl.className || '') : '',
      cells,
      row_text: norm(rawText(tr)),
    });
  }
  out.body_text = norm(rawText(document.body));
  return out;
}
"""


def scrape_dashboard(page) -> dict:
    try:
        return page.evaluate(SCRAPE_DASHBOARD_JS) or {}
    except Exception as e:
        print(f"  ⚠️ 抓取部署列表失败: {e}")
        return {"deployments": [], "body_text": body_text(page)}


def fetch_deployment_resources(page, dep_id: str) -> dict:
    """在页面上下文里调用 /api/deployments/{id}/resources（与站点前端同一接口）。"""
    try:
        data = page.evaluate(
            """async (id) => {
                try {
                    const r = await fetch(`/api/deployments/${encodeURIComponent(id)}/resources`, {
                        cache: 'no-store',
                        credentials: 'same-origin',
                        headers: { 'accept': 'application/json' }
                    });
                    let body = null;
                    try { body = await r.json(); } catch (e) { body = null; }
                    return { ok: r.ok, status: r.status, body };
                } catch (e) {
                    return { ok: false, status: 0, error: String(e) };
                }
            }""",
            str(dep_id),
        )
    except Exception as e:
        return {"ok": False, "status": 0, "error": str(e)}
    if not isinstance(data, dict):
        return {"ok": False, "status": 0, "error": "empty response"}
    return data


# ==================== 获取部署列表并合并 API / 页面数据 ====================
def collect_dashboard(page) -> dict:
    """抓取 Dashboard 的部署列表、订阅信息。"""
    result = {
        "subscription": None,
        "deployments": [],
        "dom": {},
        "data": None,
        "error": "",
    }

    dom = scrape_dashboard(page)
    result["dom"] = dom or {}
    decoded = fetch_sveltekit_data(page, "/dash")
    result["data"] = decoded

    payload = find_dashboard_payload(decoded) if decoded.get("ok") else None
    subscription = find_subscription(decoded) if decoded.get("ok") else None
    if payload and isinstance(payload.get("subscription"), dict):
        subscription = payload["subscription"]
    if subscription:
        result["subscription"] = subscription

    data_deps = []
    if payload and isinstance(payload.get("deployments"), list):
        data_deps = [d for d in payload["deployments"] if isinstance(d, dict)]
    by_id = {}
    for d in data_deps:
        if d.get("id") is not None:
            by_id[str(d["id"])] = d

    dom_items = (dom or {}).get("deployments") or []
    merged = []
    seen = set()
    for item in dom_items:
        dep = dict(item)
        dep_id = str(dep.get("id") or "")
        if dep_id and dep_id in by_id:
            info = by_id[dep_id]
            for k in (
                "name",
                "lifecycleState",
                "projectId",
                "allocatedRamMB",
                "allocatedCpuPct",
                "allocatedStorageMB",
                "createdAt",
                "owned",
                "startupConfig",
                "suspendReason",
            ):
                if k in info and info.get(k) is not None:
                    dep[k] = info[k]
            if not dep.get("name"):
                dep["name"] = info.get("name") or ""
        merged.append(dep)
        if dep_id:
            seen.add(dep_id)

    # 页面 DOM 没抓到但数据接口有：用数据接口兜底
    for info in data_deps:
        dep_id = str(info.get("id") or "")
        if not dep_id or dep_id in seen:
            continue
        dep = {
            "id": dep_id,
            "href": f"/dash/deployments/{dep_id}",
            "name": info.get("name") or dep_id,
            "subtitle": "",
            "status_label": "",
            "status_class": "",
            "cells": [],
            "row_text": "",
        }
        for k in (
            "lifecycleState",
            "projectId",
            "allocatedRamMB",
            "allocatedCpuPct",
            "allocatedStorageMB",
            "createdAt",
            "owned",
            "startupConfig",
            "suspendReason",
        ):
            if k in info:
                dep[k] = info[k]
        merged.append(dep)

    result["deployments"] = merged
    return result


# ==================== Billing 页面续期按钮 ====================
def looks_like_free_extend_label(text: str) -> bool:
    """识别 Billing 页免费套餐的「Extend your Free plan by 4 days」按钮文案（多语言）。"""
    t = norm_label(text)
    if not t or len(t) > 160 or "4" not in t:
        return False
    if not re.search(
        r"free|免费|免費|مجان|gratuit|kostenlos|gratis|бесплат|무료|ฟรี|miễn phí|ឥតគិតថ្លៃ|ücretsiz",
        t,
        re.I,
    ):
        return False
    return bool(
        re.search(
            r"extend|prolong|verläng|verleng|延長|延长|연장|延命|prodluž|forlæng|förläng|"
            r"forleng|palawakin|បន្ត|uzat|продл|продовж|gia hạn|ขยาย|更新|مدّد|مدد|"
            r"ampl[ií]|estend|estenda|rinnov|rinnova|renew",
            t,
            re.I,
        )
    )


def capture_billing_button_state(page) -> dict:
    """
    从 Billing 页面 DOM 读取免费套餐续期按钮的当前状态：
      - 已解锁：按钮可点击，文案类似 “Extend your Free plan by 4 days”
      - 冷却中：按钮禁用，文案类似 “Renewal cooldown 12:34:56” / “12:34:56 后可续期”
    返回 {found, enabled, label, title, kind}。
    """
    state = {"found": False, "enabled": False, "label": "", "title": "", "kind": "unknown"}
    try:
        btns = page.locator("button")
        count = min(btns.count(), 300)
    except Exception:
        return state

    cooldown = None
    for i in range(count):
        try:
            btn = btns.nth(i)
            if not btn.is_visible():
                continue
            label = normalize_text(btn.inner_text(timeout=800))
            title = normalize_text(btn.get_attribute("title") or "")
            cls = btn.get_attribute("class") or ""
            enabled = btn.is_enabled()
            combined = f"{label} {title}"
            if looks_like_free_extend_label(combined):
                return {
                    "found": True,
                    "enabled": bool(enabled),
                    "label": label or title,
                    "title": title,
                    "kind": "open" if enabled else "locked",
                }
            # 冷却中的按钮：禁用 + 主按钮 + 文案里有倒计时（HH:MM 或 HH:MM:SS）
            if not enabled and "btn-primary" in cls and re.search(r"\b\d{1,3}:\d{2}(?::\d{2})?\b", label):
                if cooldown is None:
                    cooldown = {
                        "found": True,
                        "enabled": False,
                        "label": label or title,
                        "title": title,
                        "kind": "cooldown",
                    }
        except Exception:
            continue
    return cooldown or state


def open_billing_page(page, timeout: int = 30) -> bool:
    print(f"💳 打开 Billing 页面: {BILLING_URL}")
    try:
        goto_with_retry(page, BILLING_URL)
    except Exception as e:
        print(f"  ⚠️ 打开 Billing 页面异常: {e}")
        return False
    page.wait_for_timeout(1500)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if "/login" in (urlparse(page.url).path or ""):
                return False
            if capture_billing_button_state(page).get("found"):
                return True
        except Exception:
            pass
        page.wait_for_timeout(500)
    return False


def collect_billing(page) -> dict:
    decoded = fetch_sveltekit_data(page, "/dash/billings")
    sub = find_subscription(decoded) if decoded.get("ok") else None
    return {
        "subscription": sub,
        "button": capture_billing_button_state(page),
        "data": decoded,
    }


# ==================== 录屏 / 点击特效 / 企微 ====================
_VIDEO_PROC = None
_VIDEO_OUT = os.path.join(VIDEO_DIR, "bothosting-auto.webm")


def start_x11_video() -> bool:
    """Linux 下用 ffmpeg x11grab 录制 Xvfb 屏幕（CloakBrowser 为真实 Chromium 窗口）。"""
    global _VIDEO_PROC
    if not ENABLE_VIDEO:
        print("ℹ️ ENABLE_VIDEO=false，已跳过录屏")
        return False
    if not sys.platform.startswith("linux"):
        print("ℹ️ 当前系统不启用 X11 屏幕录屏，已跳过录屏（截图照常生成）")
        return False
    display = os.getenv("DISPLAY", "").strip()
    if not display:
        print("ℹ️ 未检测到 DISPLAY，跳过录屏（截图照常生成）")
        return False
    ffmpeg = VIDEO_FFMPEG if (VIDEO_FFMPEG and os.path.isfile(VIDEO_FFMPEG)) else shutil.which("ffmpeg")
    if not ffmpeg:
        print("⚠️ 未找到系统 ffmpeg，跳过录屏（截图照常生成）")
        return False
    if not _ffmpeg_has_x11grab(ffmpeg):
        print("⚠️ 当前 ffmpeg 不支持 x11grab，跳过录屏（截图照常生成）")
        return False

    width, height = 1920, 1080
    try:
        rect = SB_CONTROL.get_screen_rect() if SB_CONTROL is not None else None
        if rect:
            width = int(rect.get("width") or width)
            height = int(rect.get("height") or height)
    except Exception:
        pass

    try:
        if os.path.exists(_VIDEO_OUT):
            os.remove(_VIDEO_OUT)
    except Exception:
        pass

    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "x11grab",
        "-framerate",
        "15",
        "-video_size",
        f"{width}x{height}",
        "-i",
        display,
        "-c:v",
        "libvpx",
        "-b:v",
        "1M",
        "-an",
        _VIDEO_OUT,
    ]
    try:
        _VIDEO_PROC = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        time.sleep(1.0)
        if _VIDEO_PROC.poll() is not None:
            print("⚠️ X11 录屏启动失败，继续只截图模式")
            _VIDEO_PROC = None
            return False
        print(f"🎬 已启用 X11 屏幕录屏: {_VIDEO_OUT}")
        return True
    except Exception as e:
        print(f"⚠️ X11 录屏启动异常，继续只截图模式: {e}")
        _VIDEO_PROC = None
        return False


def _ffmpeg_has_x11grab(ffmpeg: str) -> bool:
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-devices"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return "x11grab" in ((r.stdout or "") + (r.stderr or ""))
    except Exception:
        return False


def stop_x11_video() -> list:
    """停止 X11 录屏并等待 ffmpeg 写完 webm。"""
    global _VIDEO_PROC
    proc = _VIDEO_PROC
    _VIDEO_PROC = None
    if proc is None:
        return []
    try:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.terminate()
            proc.wait(timeout=10)
    except Exception as e:
        print(f"⚠️ 停止录屏异常: {e}")
    if os.path.isfile(_VIDEO_OUT) and os.path.getsize(_VIDEO_OUT) > 1024:
        print(f"🎬 运行视频已保存: {_VIDEO_OUT}")
        return [_VIDEO_OUT]
    print("ℹ️ 本次未生成视频文件")
    return []


_SESSION_VIDEOS = []


@contextmanager
def cloakbrowser_session(on_dialog=None):
    """
    按 BROWSER_ENGINE 启动浏览器并产出 Playwright page：
    - camoucat（默认，原 Camoufox）：Camoucat 隐身 Firefox（C++ 级指纹伪装 + myuri 拟人化输入）；
    - cloak：CloakBrowser 隐身 Chromium + humanize 拟人化交互（需 License Key）；
    - seleniumbase：真实 Chrome + SeleniumBase CDP + 系统级点击 Turnstile（免 Key 备选，建议配合住宅代理）。
    """
    global SB_CONTROL, _SESSION_VIDEOS
    browser = None
    pw = None
    sb = None
    sb_cm = None
    camoucat_cm = None
    xvfb_display = None
    gost_proc = None
    _SESSION_VIDEOS = []
    try:
        use_seleniumbase = BROWSER_ENGINE in ("seleniumbase", "sb", "uc")
        use_camoucat = BROWSER_ENGINE in ("camoucat", "camoufox", "fox")
        if use_camoucat:
            if CamoucatBrowser is None:
                raise RuntimeError(
                    "未安装 Camoucat，请先执行 pip install -r requirements.txt"
                )
        elif not use_seleniumbase:
            if cloak_launch is None:
                raise RuntimeError(
                    "未安装 CloakBrowser，请先执行 pip install -r requirements.txt"
                )
            if not CLOAKBROWSER_LICENSE_KEY:
                raise RuntimeError(
                    "缺少 CLOAKBROWSER_LICENSE_KEY：到 https://cloakbrowser.dev/free "
                    "免费申请后写入 .env；或设 BROWSER_ENGINE=seleniumbase 并配置 PROXY_SERVER 走免 Key 备选引擎"
                )

        effective_proxy = PROXY_SERVER
        if effective_proxy and proxy_needs_gost(effective_proxy):
            effective_proxy, gost_proc = start_gost_proxy(effective_proxy)

        if (
            BROWSER_USE_XVFB
            and sys.platform.startswith("linux")
            and not os.getenv("DISPLAY")
            and not use_camoucat
        ):
            try:
                from pyvirtualdisplay import Display

                xvfb_display = Display(visible=False, size=(1920, 1080))
                xvfb_display.start()
                os.environ["DISPLAY"] = xvfb_display.new_display_var
                print("🖥️ 已启动 Xvfb 虚拟显示")
            except Exception as e:
                print(f"⚠️ 启动 Xvfb 失败（继续尝试）: {e}")

        if use_camoucat:
            # Camoucat（原 Camoufox）文档：https://github.com/daijro/camoucat
            # - headless: False / True / "virtual"（Linux 私有 Xvfb）/ "virtual-gpu"
            # - os: 身份系统；跨 OS 身份需要 i_know_what_im_doing=True
            # - humanize=True：驱动侧 myuri 拟人化鼠标/键盘/滚动
            # - disable_coop=True：允许点击跨域 iframe（Turnstile 复选框）
            # - main_world_eval=True：page.evaluate("mw:...") 可在页面世界读 window.turnstile
            launch_kwargs = {
                "headless": CAMOUCAT_HEADLESS,
                "os": CAMOUCAT_OS,
                "locale": BROWSER_LOCALE,
                "humanize": CAMOUCAT_HUMANIZE,
                "i_know_what_im_doing": CAMOUCAT_I_KNOW,
                "disable_coop": CAMOUCAT_DISABLE_COOP,
                "main_world_eval": CAMOUCAT_MAIN_WORLD_EVAL,
                "geoip": bool(effective_proxy) and CAMOUCAT_GEOIP,
            }
            if CAMOUCAT_CANVAS_NOISE is not None:
                launch_kwargs["canvas_noise"] = CAMOUCAT_CANVAS_NOISE
            if effective_proxy:
                launch_kwargs["proxy"] = {"server": effective_proxy}
            print(
                f"🚀 启动 Camoucat（隐身 Firefox，os={CAMOUCAT_OS}，locale={BROWSER_LOCALE}，"
                f"headless={CAMOUCAT_HEADLESS}，humanize={CAMOUCAT_HUMANIZE}，"
                f"proxy={'已配置' if effective_proxy else '直连'}）..."
            )
            camoucat_cm = CamoucatBrowser(**launch_kwargs)
            browser = camoucat_cm.__enter__()
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
        elif use_seleniumbase:
            if (SB is None or sb_cdp is None) or sync_playwright is None:
                raise RuntimeError(
                    "未安装 SeleniumBase / Playwright，请先执行 pip install -r requirements.txt"
                )
            cf_rule = _cloudflare_host_resolver_rule()
            if cf_rule:
                print(f"🌐 无全局 IPv6，强制 Cloudflare 挑战域名走 IPv4: {CLOUDFLARE_IPV4}")
            if BROWSER_UC_MODE:
                uc_kwargs = {
                    "uc": True,
                    "test": True,
                    "headless": BROWSER_HEADLESS,
                    "xvfb": BROWSER_USE_XVFB,
                    "xvfb_metrics": "1920,1080",
                    "locale_code": "en",
                }
                if effective_proxy:
                    # 保留完整 scheme（如 socks5://127.0.0.1:PORT），否则 Chrome 会把它当成 HTTP 代理
                    uc_kwargs["proxy"] = effective_proxy
                if BROWSER_EXECUTABLE:
                    uc_kwargs["binary_location"] = BROWSER_EXECUTABLE
                if cf_rule:
                    uc_kwargs["chromium_arg"] = cf_rule
                print(
                    f"🚀 启动 SeleniumBase UC Mode 真实 Chrome（免 Key 备选引擎，"
                    f"proxy={effective_proxy or '直连'}）..."
                )
                sb_cm = SB(**uc_kwargs)
                sb = sb_cm.__enter__()
                try:
                    sb.uc_open_with_reconnect("about:blank", reconnect_time=2)
                    sb.activate_cdp_mode()
                    cdp_url = sb.driver._get_cdp_details()[1]
                except Exception as e:
                    print(f"⚠️ UC Mode 转 CDP 失败，回退纯 CDP Mode: {e}")
                    try:
                        sb_cm.__exit__(*sys.exc_info())
                    except Exception:
                        pass
                    sb_cm = None
                    sb = None
                if sb is not None:
                    SB_CONTROL = sb
                    pw = sync_playwright().start()
                    browser = pw.chromium.connect_over_cdp(cdp_url)
            if browser is None:
                chrome_kwargs = {
                    "lang": BROWSER_LOCALE,
                    "tzone": BROWSER_TIMEZONE,
                    "headless": BROWSER_HEADLESS,
                    "xvfb": BROWSER_USE_XVFB,
                    "xvfb_metrics": "1920,1080",
                }
                if effective_proxy:
                    chrome_kwargs["proxy"] = effective_proxy
                if BROWSER_EXECUTABLE:
                    chrome_kwargs["browser_executable_path"] = BROWSER_EXECUTABLE
                if cf_rule:
                    chrome_kwargs["browser_args"] = [cf_rule]
                print(
                    f"🚀 启动 SeleniumBase CDP 真实 Chrome（免 Key 备选引擎，"
                    f"proxy={effective_proxy or '直连'}）..."
                )
                sb = sb_cdp.Chrome(**chrome_kwargs)
                SB_CONTROL = sb
                if pw is None:
                    pw = sync_playwright().start()
                browser = pw.chromium.connect_over_cdp(sb.get_rd_url())
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
        else:
            launch_kwargs = {
                "headless": BROWSER_HEADLESS,
                "locale": BROWSER_LOCALE,
                "timezone": BROWSER_TIMEZONE,
                "humanize": CLOAK_HUMANIZE,
                "human_preset": CLOAK_HUMAN_PRESET,
                "license_key": CLOAKBROWSER_LICENSE_KEY,
            }
            if effective_proxy:
                launch_kwargs["proxy"] = effective_proxy
                launch_kwargs["geoip"] = CLOAK_GEOIP
            cf_rule = _cloudflare_host_resolver_rule()
            if cf_rule:
                launch_kwargs["args"] = [cf_rule]
            print(
                f"🚀 启动 CloakBrowser（隐身 Chromium，locale={BROWSER_LOCALE}，"
                f"headless={BROWSER_HEADLESS}，humanize={CLOAK_HUMANIZE}/{CLOAK_HUMAN_PRESET}）..."
            )
            browser = cloak_launch(**launch_kwargs)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
        if on_dialog is not None:
            page.on("dialog", on_dialog)
        try:
            context.add_init_script(INIT_CANVAS_RIPPLE_JS)
        except Exception:
            pass

        video_ok = start_x11_video()
        yield page, video_ok
    finally:
        _SESSION_VIDEOS = stop_x11_video()
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        if camoucat_cm is not None:
            try:
                camoucat_cm.__exit__(*sys.exc_info())
            except Exception:
                pass
        try:
            if xvfb_display is not None:
                xvfb_display.stop()
        except Exception:
            pass
        try:
            if pw is not None:
                pw.stop()
        except Exception:
            pass
        try:
            if sb is not None:
                sb.quit()
        except Exception:
            pass
        if sb_cm is not None:
            try:
                sb_cm.__exit__(*sys.exc_info())
            except Exception:
                pass
        stop_gost_proxy(gost_proc)
        SB_CONTROL = None


# ==================== Canvas 全局最顶层点击高亮特效 ====================
INIT_CANVAS_RIPPLE_JS = """
window.drawClickRipple = function(x, y) {
    try {
        let canvas = document.getElementById('global-click-ripple-canvas');
        if (!canvas) {
            canvas = document.createElement('canvas');
            canvas.id = 'global-click-ripple-canvas';
            canvas.style.cssText = 'position:fixed;top:0;left:0;width:100vw;height:100vh;pointer-events:none;z-index:2147483647;';
            canvas.width = window.innerWidth;
            canvas.height = window.innerHeight;
            document.documentElement.appendChild(canvas);
        }
        const ctx = canvas.getContext('2d');
        let radius = 10;
        let opacity = 1.0;

        function animate() {
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            if (opacity <= 0) return;

            ctx.beginPath();
            ctx.arc(x, y, radius, 0, Math.PI * 2);
            ctx.fillStyle = `rgba(255, 0, 0, ${opacity * 0.5})`;
            ctx.fill();

            ctx.beginPath();
            ctx.arc(x, y, radius + 2, 0, Math.PI * 2);
            ctx.strokeStyle = `rgba(255, 0, 0, ${opacity})`;
            ctx.lineWidth = 3;
            ctx.stroke();

            radius += 1.5;
            opacity -= 0.04;
            requestAnimationFrame(animate);
        }
        animate();
    } catch(e) {
        console.error('Ripple Canvas Error:', e);
    }
};
"""


def trigger_ripple(page, x: float, y: float):
    try:
        page.evaluate(f"window.drawClickRipple && window.drawClickRipple({x}, {y})")
    except Exception:
        pass


_MOUSE_POS = {}


def _human_pause(min_sec: float = 0.08, max_sec: float = 0.25):
    """随机停顿，避免动作间隔固定成机器节奏。"""
    time.sleep(random.uniform(min_sec, max_sec))


def _viewport_size(page) -> tuple:
    try:
        vs = page.viewport_size
        if vs:
            return int(vs.get("width") or 1280), int(vs.get("height") or 720)
    except Exception:
        pass
    try:
        size = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
        return int(size.get("w") or 1280), int(size.get("h") or 720)
    except Exception:
        return 1280, 720


def _bezier_points(p0, p1, p2, p3, n: int):
    pts = []
    for i in range(1, n + 1):
        t = i / n
        mt = 1.0 - t
        x = mt**3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t**3 * p3[0]
        y = mt**3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t**3 * p3[1]
        pts.append((x, y))
    return pts


def human_mouse_move(page, x: float, y: float):
    """用带随机控制点的三次贝塞尔曲线移动鼠标。"""
    key = id(page)
    vw, vh = _viewport_size(page)
    start = _MOUSE_POS.get(key)
    if (
        start is None
        or not (0 <= start[0] <= vw)
        or not (0 <= start[1] <= vh)
    ):
        start = (random.uniform(vw * 0.15, vw * 0.85), random.uniform(vh * 0.15, vh * 0.85))

    dx, dy = x - start[0], y - start[1]
    dist = math.hypot(dx, dy)
    if dist < 2:
        page.mouse.move(x, y)
        _MOUSE_POS[key] = (x, y)
        return

    # 垂直于移动方向随机偏移控制点，形成自然的弧线
    nx, ny = -dy / dist, dx / dist
    bend1 = random.uniform(-0.22, 0.22) * dist
    bend2 = random.uniform(-0.18, 0.18) * dist
    c1 = (
        start[0] + dx * random.uniform(0.2, 0.4) + nx * bend1,
        start[1] + dy * random.uniform(0.2, 0.4) + ny * bend1,
    )
    c2 = (
        start[0] + dx * random.uniform(0.6, 0.8) + nx * bend2,
        start[1] + dy * random.uniform(0.6, 0.8) + ny * bend2,
    )
    points = _bezier_points(start, c1, c2, (x, y), random.randint(18, 30))
    skip_every = random.randint(2, 4)
    for i, (px, py) in enumerate(points):
        page.mouse.move(px, py)
        if i % skip_every == 0:
            time.sleep(random.uniform(0.004, 0.016))
    _human_pause(0.04, 0.12)
    page.mouse.move(x, y)
    _MOUSE_POS[key] = (x, y)


def human_click_point(page, x: float, y: float):
    """在页面坐标处执行一次带随机停顿、真实鼠标按下/抬起的点击。"""
    human_mouse_move(page, x, y)
    _human_pause(0.05, 0.16)
    trigger_ripple(page, x, y)
    page.mouse.down()
    time.sleep(random.uniform(0.045, 0.13))
    page.mouse.up()
    _human_pause(0.06, 0.18)


def visual_click_locator(page, locator) -> bool:
    """模拟真人点击：滚动、随机落点、贝塞尔鼠标轨迹、随机按压时长。"""
    try:
        locator.scroll_into_view_if_needed(timeout=5000)
        _human_pause(0.08, 0.22)
        box = locator.bounding_box()
        if box and box["width"] > 0 and box["height"] > 0:
            # 落点取元素内部随机位置，避免每次都精准点正中心
            x = box["x"] + box["width"] * random.uniform(0.28, 0.72)
            y = box["y"] + box["height"] * random.uniform(0.28, 0.72)
            print(f"  🎯 模拟点击: ({x:.1f}, {y:.1f})")
            human_click_point(page, x, y)
            return True
        _human_pause(0.05, 0.12)
        locator.click(force=True)
        return True
    except Exception as e:
        print(f"  ⚠️ 坐标点击异常，降级原生点击: {e}")
        try:
            _human_pause(0.05, 0.12)
            locator.click(force=True)
            return True
        except Exception:
            return False


def human_type_text(page, text: str, min_delay: float = None, max_delay: float = None):
    """逐字符输入，带随机击键间隔和偶尔的思考停顿；默认速度偏慢，避免表单填写过快。"""
    min_delay = HUMAN_TYPE_MIN_DELAY if min_delay is None else min_delay
    max_delay = HUMAN_TYPE_MAX_DELAY if max_delay is None else max_delay
    for ch in text:
        page.keyboard.type(ch)
        time.sleep(random.uniform(min_delay, max_delay))
        # 空格、@、点、横线等位置偶尔多停一下，更接近真实输入节奏
        if ch in " @._-":
            time.sleep(random.uniform(0.08, 0.22))
        if random.random() < HUMAN_TYPE_PAUSE_RATE:
            time.sleep(random.uniform(0.18, 0.45))


def human_fill(page, locator, text: str) -> bool:
    """用真实鼠标聚焦 + 键盘逐字输入；失败时才回退到 fill。"""
    if not visual_click_locator(page, locator):
        return False
    _human_pause(0.18, 0.42)
    mod = "Meta" if sys.platform == "darwin" else "Control"
    try:
        page.keyboard.press(f"{mod}+A")
        _human_pause(0.04, 0.1)
        page.keyboard.press("Backspace")
    except Exception:
        pass
    _human_pause(0.12, 0.28)
    try:
        human_type_text(page, text)
    except Exception as e:
        print(f"  ⚠️ 逐字输入异常，回退 fill: {e}")
        locator.fill(text)
        return True
    try:
        if locator.input_value() != text:
            print("  ⚠️ 逐字输入结果不一致，使用 fill 兜底")
            locator.fill(text)
    except Exception:
        pass
    _human_pause(0.22, 0.55)
    return True


# ==================== 企微发送（自动分片） ====================
# 企业微信机器人 text 消息 content 上限为 2048 字节（UTF-8），超了会直接报错整条发不出去。
WECHAT_MAX_BYTES = 2000


def _split_by_bytes(text: str, limit: int = WECHAT_MAX_BYTES) -> list:
    """按 UTF-8 字节数切分文本，优先在换行处断开。"""
    pieces, buf, buf_bytes = [], [], 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > limit:
            if buf:
                pieces.append("".join(buf))
                buf, buf_bytes = [], 0
            chunk = ""
            for ch in line:
                if len((chunk + ch).encode("utf-8")) > limit:
                    pieces.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            if chunk:
                buf, buf_bytes = [chunk], len(chunk.encode("utf-8"))
            continue
        if buf_bytes + line_bytes > limit:
            pieces.append("".join(buf))
            buf, buf_bytes = [line], line_bytes
        else:
            buf.append(line)
            buf_bytes += line_bytes
    if buf:
        pieces.append("".join(buf))
    return [x for x in pieces if x.strip()]


def send_wechat(content: str) -> bool:
    """发送企微文本消息；超过单条上限时自动分片发送。"""
    if not WECHAT_WEBHOOK_KEY:
        print("⚠️ 未配置 WECHAT_WEBHOOK_KEY，跳过企微通知")
        return False

    url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={WECHAT_WEBHOOK_KEY}"
    total_bytes = len(content.encode("utf-8"))
    chunks = _split_by_bytes(content)

    if len(chunks) > 1:
        print(
            f"📨 内容 {total_bytes} 字节超过单条上限 {WECHAT_MAX_BYTES}，分 {len(chunks)} 条发送"
        )

    all_ok = True
    for idx, chunk in enumerate(chunks, 1):
        body = chunk if len(chunks) == 1 else f"（{idx}/{len(chunks)}）\n{chunk}"
        try:
            resp = requests.post(
                url,
                json={"msgtype": "text", "text": {"content": body}},
                timeout=15,
            )
            result = resp.json()
            print(f"📤 企微响应结果[{idx}/{len(chunks)}]: {result}")
            if result.get("errcode") != 0:
                all_ok = False
        except Exception as e:
            print(f"❌ 企微发送失败[{idx}/{len(chunks)}]: {e}")
            all_ok = False
        if idx < len(chunks):
            time.sleep(1)  # 避免触发企微频控（20 条/分钟）

    return all_ok


# ==================== Turnstile 验证处理 ====================
def _turnstile_inputs(page, scope: str = "") -> list:
    """读取指定范围内的 Turnstile 隐藏 token input，返回 [(input_id, value), ...]。"""
    try:
        root = page.locator(scope) if scope else page
        loc = root.locator(
            'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
        )
        out = []
        for i in range(loc.count()):
            el = loc.nth(i)
            out.append((el.get_attribute("id") or "", el.get_attribute("value") or ""))
        return out
    except Exception:
        return []


def _turnstile_global_response(page) -> str:
    """兜底：直接向页面上的 turnstile 实例查询 response token。"""
    expr = """() => {
        try {
            if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
                return window.turnstile.getResponse() || '';
            }
        } catch (e) {}
        return '';
    }"""
    if BROWSER_ENGINE in ("camoucat", "camoufox", "fox") and CAMOUCAT_MAIN_WORLD_EVAL:
        # Camoucat 的 page.evaluate 默认跑在隔离世界，看不到页面自己的 window.turnstile；
        # 用 "mw:" 前缀在页面世界执行（需要 launch 时 main_world_eval=True）。
        try:
            val = page.evaluate("mw:" + expr)
            return str(val or "")
        except Exception:
            pass
    try:
        val = page.evaluate(expr)
        return str(val or "")
    except Exception:
        return ""


def get_turnstile_token(page, scope: str = "") -> str:
    """读取 Turnstile 生成的 token；scope 可限定到具体表单/组件避免串 token。"""
    for _, value in _turnstile_inputs(page, scope):
        if len(value) > 20:
            return value
    # scope 内没有时，用全局 turnstile 实例兜底（页面同一时间通常只有一个 widget）
    glob = _turnstile_global_response(page)
    if len(glob) > 20:
        return glob
    return ""


def turnstile_widget_ids(page, scope: str = "") -> list:
    """由隐藏 input 的 id 推导 Turnstile widget id（cf-chl-widget-xxxx_response -> cf-chl-widget-xxxx）。"""
    ids = []
    for input_id, _ in _turnstile_inputs(page, scope):
        if input_id.endswith("_response"):
            ids.append(input_id[: -len("_response")])
        elif input_id:
            ids.append(input_id)
    return ids


def ensure_turnstile_passed(page, timeout: int = 60, scope: str = "") -> bool:
    """
    等待并完成指定范围内的 Turnstile 验证。

    实测要点：
    1. 站点的 Turnstile iframe 可能位于 Shadow DOM 中，普通 CSS 选择器 / frame_locator
       找不到；但 page.frames 里能拿到该 frame，并可通过隐藏 input 的 id 与 frame.name
       对齐（cf-chl-widget-xxxx）。
    2. 登录页有 Turnstile，续期弹窗里还有一个独立的 Turnstile；点击前都必须先通过。
    """
    label = f"scope={scope}" if scope else "scope=all"
    print(f"🛡️ 开始进行 Turnstile 验证检查（{label}）...")
    deadline = time.time() + timeout
    last_click = {}
    click_attempt = {}
    last_debug = 0.0
    feedback_count = 0
    last_token = ""
    token_seen_at = 0.0
    started_at = time.time()
    click_positions = [{"x": 30, "y": 32}, {"x": 45, "y": 32}, {"x": 60, "y": 32}]

    while time.time() < deadline:
        # 1) 检查目标范围内的隐藏 input token
        token = get_turnstile_token(page, scope)
        if token:
            now = time.time()
            if token != last_token:
                last_token = token
                token_seen_at = now
                print("  ℹ️ Turnstile 已生成 Token，等待验证稳定…")
            elif now - token_seen_at >= 1.5:
                print("  🎉 Turnstile 验证通过（Token 已稳定）")
                return True
            time.sleep(0.4)
            continue
        else:
            last_token = ""
            token_seen_at = 0.0

        # 2) 找到对应的 Turnstile frame（按 widget id 精确匹配；跳过其它 iframe）
        widget_ids = turnstile_widget_ids(page, scope)
        cf_frames = []
        try:
            for f in page.frames:
                url = getattr(f, "url", "") or ""
                name = getattr(f, "name", "") or ""
                if "challenges.cloudflare.com" not in url:
                    continue
                # -fr 是 Turnstile 的失败反馈(frame)；不是验证组件，不能点击它
                if name.endswith("-fr"):
                    continue
                if widget_ids:
                    matched = False
                    for w in widget_ids:
                        if not w:
                            continue
                        # UC 模式下 frame.name 可能为空，且 iframe URL 里只有 widget id 的短后缀
                        # （如 cf-chl-widget-p0388 -> URL 含 .../rch/p0388/0x4AAAA...）
                        short = w[len("cf-chl-widget-"):] if w.startswith("cf-chl-widget-") else w
                        if w == name or w in url or (short and short in url):
                            matched = True
                            break
                    if matched:
                        cf_frames.append(f)
                elif "turnstile" in url or "cf-chl" in url or name.startswith("cf-chl"):
                    cf_frames.append(f)
        except Exception:
            cf_frames = []

        # 出现 Turnstile 反馈 frame 通常代表本轮验证失败，快速返回给上层刷新重试，
        # 不要干等整个 timeout。
        try:
            fb = [
                f for f in page.frames
                if (getattr(f, "name", "") or "").endswith("-fr")
            ]
            feedback_count = feedback_count + 1 if fb else 0
            if feedback_count >= 2:
                print("  ⚠️ 检测到 Turnstile 失败反馈报告（Feedback），结束本轮验证")
                return False
        except Exception:
            pass

        # Turnstile iframe 加载失败（网络切换 / chrome-error）时快速返回，让上层刷新重试
        try:
            if any(
                (getattr(f, "url", "") or "").startswith("chrome-error://")
                for f in page.frames
            ):
                print("  ⚠️ Turnstile iframe 加载失败（网络错误），结束本轮验证")
                return False
        except Exception:
            pass

        for frame in cf_frames:
            key = (
                getattr(frame, "name", "") or "",
                (getattr(frame, "url", "") or "")[:160],
            )
            now = time.time()
            if now - last_click.get(key, 0.0) < 3.0:
                continue

            # Turnstile frame 内出现明确错误提示时，跳过点击，快速失败重试
            try:
                ftxt = normalize_text(frame.locator("body").inner_text(timeout=800))
            except Exception:
                ftxt = ""
            if ftxt and re.search(
                r"验证失败|出错|请重试|无法验证|verification failed|something went wrong|"
                r"try again|failed to verify|no se pudo verificar|échec|erreur|fehlgeschlagen",
                ftxt,
                re.I,
            ):
                print(f"  ⚠️ Turnstile 组件报错: {ftxt[:120]}")
                return False

            # 先给 Turnstile 一点自动完成的时间，避免刚加载就连续点击干扰挑战
            if now - started_at < 3.0:
                continue

            clicked = False
            # 2a) 如果页面已经出现 checkbox / label，优先用模拟人类点击
            for sel in ('input[type="checkbox"]', '[role="checkbox"]', "label"):
                try:
                    loc = frame.locator(sel)
                    if loc.count() > 0:
                        target = loc.first
                        ok = False
                        try:
                            ok = visual_click_locator(page, target)
                        except Exception:
                            ok = False
                        if not ok:
                            target.click(timeout=3000, force=True)
                        print(f"  🎯 已点击 Turnstile 复选框（{sel}）")
                        clicked = True
                        break
                except Exception:
                    pass

            # 2b) 否则轮换点击 iframe 内复选框常见坐标（每次只点一个位置，降低重复点击干扰）
            if not clicked:
                try:
                    body = frame.locator("body")
                    if body.count() > 0:
                        idx = click_attempt.get(key, 0)
                        pos = click_positions[idx % len(click_positions)]
                        click_attempt[key] = idx + 1
                        print(f"  🎯 点击 Turnstile 组件区域 {pos}，等待验证…")
                        clicked_box = False
                        try:
                            body_box = body.bounding_box()
                            if body_box and body_box["width"] > 0 and body_box["height"] > 0:
                                vw, vh = _viewport_size(page)
                                cx = body_box["x"] + pos["x"]
                                cy = body_box["y"] + pos["y"]
                                if 0 <= cx <= vw and 0 <= cy <= vh:
                                    human_click_point(page, cx, cy)
                                    clicked_box = True
                        except Exception:
                            clicked_box = False
                        if not clicked_box:
                            try:
                                body.click(position=pos, timeout=2000)
                            except Exception:
                                pass
                        time.sleep(0.3)
                        # 下一轮循环会检查 token 是否稳定后再放行
                except Exception as e:
                    print(f"  ℹ️ Turnstile 点击尝试失败: {e}")
            last_click[key] = time.time()

        # 3) 每 5 秒打印一次诊断信息，便于排查 Cloudflare 状态
        if time.time() - last_debug >= 5:
            last_debug = time.time()
            info = []
            for f in cf_frames:
                try:
                    txt = ""
                    try:
                        txt = (f.locator("body").inner_text(timeout=800) or "")[:80]
                    except Exception:
                        pass
                    info.append(
                        {
                            "name": getattr(f, "name", ""),
                            "title": f.title() if hasattr(f, "title") else "",
                            "text": txt,
                        }
                    )
                except Exception:
                    pass
            token_len = len(get_turnstile_token(page, scope))
            inputs_len = len(_turnstile_inputs(page, scope))
            print(
                f"  ℹ️ Turnstile 状态（{label}）: frames={len(cf_frames)} "
                f"inputs={inputs_len} token_len={token_len} widget_ids={widget_ids[:2]} {info}"
            )

        time.sleep(1)

    print(f"  ⚠️ Turnstile 验证超时或未生成 Token（{label}）")
    return False


# ==================== 登录流程 ====================
def visible_login_error(page) -> str:
    """
    只读取登录表单里的错误提示（p.alert[role=alert]）。

    注意：不要用全页 [role="alert"]！登录成功跳到 Dashboard 后，免费套餐续期横幅
    同样是 role="alert"，页面跳转瞬间会被误判成“登录失败”，并把续期横幅当错误发给企微。
    """
    try:
        return page.evaluate(
            """() => {
                const pwd = document.querySelector('#ea-password');
                const form = pwd ? pwd.closest('form') : null;
                const scope = form || document;
                const els = Array.from(scope.querySelectorAll('p.alert[role="alert"], .alert[role="alert"]'));
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    if (!r || r.width <= 0 || r.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden') continue;
                    const t = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (t && t.length >= 2 && t.length <= 500) return t;
                }
                return '';
            }"""
        ) or ""
    except Exception:
        return ""


def dashboard_markers_present(page) -> bool:
    """页面是否已经渲染出 Dashboard 的部署区块（不依赖 URL，规避跳转瞬间的竞态）。"""
    try:
        dep_heading = page.locator("#dep")
        if dep_heading.count() > 0 and dep_heading.first.is_visible():
            return True
        if page.locator("table.ptable.rows.deps tbody tr").count() > 0:
            return True
        if page.locator(".empty-note").count() > 0:
            return True
    except Exception:
        pass
    return False


def wait_login_form_ready(page, timeout: int = 60) -> bool:
    deadline = time.time() + timeout
    last_note = 0.0
    while time.time() < deadline:
        try:
            loc = page.locator("#email")
            if loc.count() > 0 and loc.first.is_visible():
                return True
            title = page.title()
            if time.time() - last_note > 5:
                last_note = time.time()
                print(f"  ⏳ 等待登录页加载… 当前标题: {title!r} URL: {page.url}")
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return False


def wait_dashboard_ready(page, timeout: int = 60) -> bool:
    """等待 Dashboard 的部署区块 / 空状态出现。"""
    deadline = time.time() + timeout
    last_note = 0.0
    while time.time() < deadline:
        try:
            path = urlparse(page.url).path or ""
            if "/login" in path:
                return False
            if page.locator("#dep").count() > 0 and page.locator("#dep").first.is_visible():
                page.wait_for_timeout(1200)
                return True
            if page.locator("table.ptable.rows.deps tbody tr").count() > 0:
                page.wait_for_timeout(1200)
                return True
            if page.locator(".empty-note").count() > 0:
                page.wait_for_timeout(1200)
                return True
            if time.time() - last_note > 5:
                last_note = time.time()
                print(f"  ⏳ 等待 Dashboard 数据加载… URL: {page.url}")
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return False


def login(page, login_attempt: int = 1) -> tuple:
    """打开登录页 -> 填邮箱 Continue with email -> 填密码 -> Turnstile -> Sign in。

    Turnstile 失败（组件报错 / Feedback frame / 超时）或页面加载失败时，清 Cookie、
    刷新登录页重新尝试，最多 LOGIN_MAX_ATTEMPTS 次。
    """
    suffix = f"_attempt{login_attempt}" if login_attempt > 1 else ""
    print(f"🌐 打开登录页（第 {login_attempt}/{LOGIN_MAX_ATTEMPTS} 次）: {LOGIN_URL}")

    # 清掉上一轮失败可能遗留的 cookie / Turnstile 状态，拿到全新的挑战
    try:
        page.context.clear_cookies()
    except Exception:
        pass
    try:
        if SB_CONTROL is not None:
            SB_CONTROL.clear_cookies()
    except Exception:
        pass

    try:
        goto_with_retry(page, LOGIN_URL)
    except Exception as e:
        print(f"❌ 打开登录页异常: {e}")
        if login_attempt < LOGIN_MAX_ATTEMPTS:
            page.wait_for_timeout(2000)
            return login(page, login_attempt + 1)
        return False, f"打开登录页失败: {e}"
    page.wait_for_timeout(2000)

    if not wait_login_form_ready(page, timeout=60):
        shot(page, f"01_login_page_failed{suffix}")
        if login_attempt < LOGIN_MAX_ATTEMPTS:
            print(f"⚠️ 登录页未加载出邮箱输入框，刷新登录页重试（{login_attempt + 1}/{LOGIN_MAX_ATTEMPTS}）…")
            page.wait_for_timeout(2000)
            return login(page, login_attempt + 1)
        return False, "登录页未能加载出邮箱输入框（可能被 Cloudflare 拦截）"

    shot(page, f"01_login_page{suffix}")

    email_input = page.locator("#email").first
    human_fill(page, email_input, ACCOUNT_USER)
    _human_pause(0.25, 0.55)

    email_form = page.locator("form:has(#email)").first
    email_btn = email_form.locator('button[type="submit"]').first
    if email_btn.count() == 0:
        if login_attempt < LOGIN_MAX_ATTEMPTS:
            page.wait_for_timeout(1500)
            return login(page, login_attempt + 1)
        return False, "未找到「Continue with email」提交按钮"
    print("📨 点击 Continue with email，进入密码步骤…")
    if not visual_click_locator(page, email_btn):
        if login_attempt < LOGIN_MAX_ATTEMPTS:
            page.wait_for_timeout(1500)
            return login(page, login_attempt + 1)
        return False, "点击 Continue with email 按钮失败"

    pwd = page.locator("#ea-password").first
    try:
        pwd.wait_for(state="visible", timeout=20000)
    except Exception:
        shot(page, f"02_password_step_failed{suffix}")
        err = visible_login_error(page)
        if login_attempt < LOGIN_MAX_ATTEMPTS:
            print(f"⚠️ 未出现 Password 输入框{('：' + err) if err else ''}，刷新登录页重试…")
            page.wait_for_timeout(1500)
            return login(page, login_attempt + 1)
        return False, f"未出现 Password 输入框{('：' + err) if err else ''}"
    page.wait_for_timeout(800)
    shot(page, f"02_password_step{suffix}")

    human_fill(page, pwd, ACCOUNT_PASS)
    _human_pause(0.25, 0.6)

    scope = "form:has(#ea-password)"
    signin_form = page.locator(scope).first
    signin_btn = signin_form.locator('button[type="submit"]').first

    for api_attempt in range(1, 3):
        # 1) 等待 Turnstile 通过
        if not ensure_turnstile_passed(page, timeout=TURNSTILE_TIMEOUT, scope=scope):
            shot(page, f"03_turnstile_failed_{api_attempt}{suffix}")
            if login_attempt < LOGIN_MAX_ATTEMPTS:
                print(f"⚠️ Turnstile 验证失败，刷新登录页重试（{login_attempt + 1}/{LOGIN_MAX_ATTEMPTS}）…")
                page.wait_for_timeout(1500)
                return login(page, login_attempt + 1)
            return False, "Cloudflare Turnstile 验证未通过"
        shot(page, f"03_turnstile_ok_{api_attempt}{suffix}")

        # 2) 点击 Sign in
        try:
            signin_btn.wait_for(state="visible", timeout=10000)
        except Exception:
            pass
        print("🔐 点击 Sign in 登录…")
        if not visual_click_locator(page, signin_btn):
            if login_attempt < LOGIN_MAX_ATTEMPTS:
                page.wait_for_timeout(1500)
                return login(page, login_attempt + 1)
            return False, "点击 Sign in 按钮失败"

        # 3) 等待登录结果（URL 离开 /login 或出现错误提示）
        deadline = time.time() + 45
        last_err = ""
        while time.time() < deadline:
            try:
                path = urlparse(page.url).path or ""
                if "/login/2fa" in path or path.endswith("/2fa"):
                    shot(page, f"04_login_2fa{suffix}")
                    return False, "账号启用了两步验证（2FA），脚本暂不支持，请手动处理"
                if "/login" not in path and page.url or dashboard_markers_present(page):
                    # 登录成功（URL 已离开 /login，或页面已经渲染出 Dashboard 内容）
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    page.wait_for_timeout(1500)
                    print(f"✅ 登录成功，当前页面: {page.url}")
                    return True, ""
                err = visible_login_error(page)
                if err:
                    # 确认仍是登录页再判定失败；若已跳转 Dashboard，则按登录成功处理
                    page.wait_for_timeout(800)
                    path_after = urlparse(page.url).path or ""
                    if "/login" not in path_after and page.url or dashboard_markers_present(page):
                        continue
                    last_err = err
                    # 明确错误（如密码错误）无需等到 45s 超时
                    break
            except Exception:
                pass
            time.sleep(0.8)

        shot(page, f"04_login_failed_{api_attempt}{suffix}")
        path_now = urlparse(page.url).path or ""
        captcha_like = bool(
            not last_err
            or re.search(
                r"captcha|turnstile|challenge|bot|验证|人机|robot|human|verif",
                last_err,
                re.I,
            )
        )
        if "/login" in path_now.lower() and api_attempt < 2 and captcha_like:
            print(f"⚠️ 登录未成功（{last_err or '无错误文案'}），重新等待 Turnstile 后重试…")
            page.wait_for_timeout(1500)
            continue
        if "/login" in path_now.lower() and login_attempt < LOGIN_MAX_ATTEMPTS and captcha_like:
            print(f"⚠️ 登录未成功（{last_err or '无错误文案'}），刷新登录页重试（{login_attempt + 1}/{LOGIN_MAX_ATTEMPTS}）…")
            page.wait_for_timeout(1500)
            return login(page, login_attempt + 1)
        return False, f"登录失败，仍停留在登录页{('：' + last_err) if last_err else ''}"

    return False, "登录失败"


# ==================== 续期流程 ====================
def find_renew_trigger(page):
    """
    查找「续期 4 天」入口按钮。
    返回 (locator, in_dialog, prompt_text)。
    """
    # 1) 如果续期弹窗已经打开，直接返回弹窗里的主按钮
    dialog = page.locator("#renew-dialog")
    try:
        if dialog.count() > 0 and dialog.first.is_visible():
            btn = dialog.locator("button.btn-primary").first
            if btn.count() > 0:
                return btn, True, normalize_text(dialog.inner_text())
    except Exception:
        pass

    # 2) 在 banner 区域寻找带续期文案的按钮
    banners = page.locator(".banner")
    prompt_text = ""
    try:
        banner_count = min(banners.count(), 30)
    except Exception:
        banner_count = 0
    for i in range(banner_count):
        b = banners.nth(i)
        try:
            if not b.is_visible():
                continue
            txt = normalize_text(b.inner_text())
            if not txt:
                continue
            btns = b.locator("button")
            for j in range(min(btns.count(), 20)):
                btn = btns.nth(j)
                try:
                    if not btn.is_visible():
                        continue
                    label = normalize_text(btn.inner_text())
                    if norm_label(label) in RENEW4_LABELS or (
                        label and RENEW_TEXT_RE.search(label) and len(label) <= 60
                    ):
                        if not prompt_text and RENEW_TEXT_RE.search(txt):
                            prompt_text = txt[:400]
                        return btn, False, prompt_text
                except Exception:
                    continue
            if not prompt_text and RENEW_TEXT_RE.search(txt):
                prompt_text = txt[:400]
        except Exception:
            continue

    # 3) 兜底：页面上任意可见的「续期 4 天」按钮（页面结构改名时仍可用）
    try:
        btns = page.locator("button")
        for i in range(min(btns.count(), 300)):
            btn = btns.nth(i)
            try:
                if not btn.is_visible():
                    continue
                label = normalize_text(btn.inner_text())
                if norm_label(label) in RENEW4_LABELS:
                    return btn, False, prompt_text
            except Exception:
                continue
    except Exception:
        pass

    # 4) Billing 页面：免费套餐的「Extend your Free plan by 4 days」按钮
    try:
        btns = page.locator("button")
        for i in range(min(btns.count(), 300)):
            btn = btns.nth(i)
            try:
                if not btn.is_visible() or not btn.is_enabled():
                    continue
                label = normalize_text(btn.inner_text())
                title = normalize_text(btn.get_attribute("title") or "")
                if looks_like_free_extend_label(f"{label} {title}"):
                    return btn, False, label or title
            except Exception:
                continue
    except Exception:
        pass

    return None, False, prompt_text


def wait_dialog_result(page, timeout: int = 90) -> tuple:
    """
    等待续期弹窗关闭（成功）或出现错误提示（失败）。
    返回 (success, error_text)。
    """
    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        try:
            dialog = page.locator("#renew-dialog")
            if dialog.count() == 0 or not dialog.first.is_visible():
                return True, ""
            err = page.evaluate(
                """() => {
                    const dlg = document.getElementById('renew-dialog');
                    if (!dlg) return '';
                    // 注意：宽限期说明本身也是 .bd-note.err（没有 role=alert），
                    // 只有真正报错的段落才带 role="alert"，不要误判成失败。
                    const els = Array.from(dlg.querySelectorAll('[role="alert"]'));
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        if (!r || r.width <= 0 || r.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden') continue;
                        const t = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (t) return t;
                    }
                    return '';
                }"""
            )
            if err:
                last_err = str(err)
                # 出现错误文案后，观察 1.5 秒确认对话框仍在（避免瞬态提示）
                page.wait_for_timeout(1500)
                if page.locator("#renew-dialog").count() > 0 and page.locator("#renew-dialog").first.is_visible():
                    return False, last_err
        except Exception:
            pass
        time.sleep(1)
    return False, last_err or "续期请求超时（续期弹窗未关闭）"


def capture_success_toast(page) -> str:
    """捕获续期成功后页面上短暂出现的成功提示（toast / 横幅）。"""
    try:
        return page.evaluate(
            """() => {
                const sels = ['.toast', '[role="status"]', '.banner.info', '.banner.ok', '.alert.ok', '.swal2-popup'];
                const re = /(renewed|rescued|已续期|已續期|续期成功|續期成功|套餐已恢复|方案已挽回|更新しました|延長|延장|продлено|prodlouženo|fornyet|förnyad|renovado|renouvelé|verlängert|yenilendi|gia hạn thêm|na-renew|បានបន្ត)/i;
                for (const sel of sels) {
                    for (const el of document.querySelectorAll(sel)) {
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        if (!r || r.width <= 0 || r.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden') continue;
                        const t = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (t && re.test(t)) return t.slice(0, 500);
                    }
                }
                return '';
            }"""
        ) or ""
    except Exception:
        return ""


def handle_renewal(
    page,
    result: dict,
    before_subscription: dict = None,
    reset: bool = True,
    source: str = "dashboard",
):
    """检测并执行免费套餐续期。结果写入 result['renewal']。

    reset=False 用于从 Billing 页面二次检查时复用已有续期信息（保留续期前提示）。
    """
    existing = result.get("renewal") if not reset else None
    if not reset and isinstance(existing, dict):
        renewal = existing
        renewal["detected"] = False
        renewal["attempted"] = False
        renewal["success"] = False
        renewal["error"] = ""
        renewal["message"] = ""
        renewal["after_due"] = None
        renewal["source"] = source
        renewal.setdefault("prompt_text", "")
        renewal.setdefault("prompt_before", "")
        renewal.setdefault("prompt_after", "")
        if not renewal.get("before_due"):
            renewal["before_due"] = (before_subscription or {}).get("freeRenewalDueAt")
    else:
        renewal = {
            "detected": False,
            "prompt_text": "",
            "prompt_before": "",
            "prompt_after": "",
            "attempted": False,
            "success": False,
            "error": "",
            "message": "",
            "before_due": (before_subscription or {}).get("freeRenewalDueAt"),
            "after_due": None,
            "dialog_text": "",
            "source": source,
        }
        result["renewal"] = renewal

    btn, in_dialog, prompt_text = find_renew_trigger(page)
    renewal["prompt_text"] = prompt_text or renewal.get("prompt_text", "")
    if prompt_text and not renewal.get("prompt_before"):
        renewal["prompt_before"] = prompt_text
    if btn is None:
        if prompt_text:
            renewal["detected"] = True
            renewal["error"] = "检测到续期提示，但未找到可点击的续期按钮"
            renewal["message"] = renewal["error"]
            print(f"⚠️ {renewal['error']}")
        else:
            renewal["message"] = "未检测到免费套餐续期提示"
            print("ℹ️ 未检测到免费套餐续期提示，跳过续期")
        return

    renewal["detected"] = True
    # 提示文案尽可能去掉按钮文字，只保留标题 / 说明
    try:
        banner_prompt = btn.evaluate(
            """(el) => {
                const b = el.closest('.banner');
                if (!b) return '';
                const c = b.cloneNode(true);
                c.querySelectorAll('button, a').forEach((x) => x.remove());
                return (c.innerText || c.textContent || '').replace(/\\s+/g, ' ').trim();
            }"""
        )
        if banner_prompt:
            renewal["prompt_text"] = str(banner_prompt)[:500]
            if not renewal.get("prompt_before"):
                renewal["prompt_before"] = renewal["prompt_text"]
            prompt_text = renewal["prompt_text"]
    except Exception:
        pass
    print(f"🔄 检测到免费套餐续期提示：{prompt_text[:120] or '(banner)'}")
    shot(page, "05_renewal_prompt")

    if in_dialog:
        # 已经处于续期弹窗中（例如上层流程已点击）
        dialog = page.locator("#renew-dialog").first
    else:
        if not visual_click_locator(page, btn):
            renewal["error"] = "点击续期按钮失败"
            renewal["message"] = renewal["error"]
            return
        dialog = page.locator("#renew-dialog").first
        try:
            dialog.wait_for(state="visible", timeout=15000)
        except Exception:
            shot(page, "06_renew_dialog_failed")
            renewal["error"] = "点击续期按钮后未出现续期弹窗"
            renewal["message"] = renewal["error"]
            print(f"❌ {renewal['error']}")
            return

    page.wait_for_timeout(800)
    try:
        renewal["dialog_text"] = normalize_text(dialog.inner_text())
    except Exception:
        pass
    shot(page, "06_renew_dialog")

    # 弹窗中的第二个 Turnstile
    if not ensure_turnstile_passed(page, timeout=TURNSTILE_TIMEOUT, scope="#renew-dialog"):
        renewal["error"] = "续期弹窗中的 Cloudflare Turnstile 验证未通过"
        renewal["message"] = renewal["error"]
        shot(page, "07_renew_turnstile_failed")
        print(f"❌ {renewal['error']}")
        return

    shot(page, "07_renew_turnstile_ok")

    # 弹窗内的主按钮（多语言文案，不按文字查找）
    try:
        primary = page.locator("#renew-dialog button.btn-primary").first
        primary.wait_for(state="visible", timeout=10000)
    except Exception:
        renewal["error"] = "续期弹窗中未找到续期按钮"
        renewal["message"] = renewal["error"]
        print(f"❌ {renewal['error']}")
        return

    # 等待按钮解除禁用（Turnstile token 生效）
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if primary.is_enabled():
                break
        except Exception:
            pass
        time.sleep(0.5)

    renewal["attempted"] = True
    print("🔄 点击「续期 4 天」…")
    if not visual_click_locator(page, primary):
        renewal["error"] = "点击续期按钮失败"
        renewal["message"] = renewal["error"]
        return

    success, err = wait_dialog_result(page, timeout=90)
    renewal["success"] = bool(success)
    if success:
        renewal["message"] = "续期成功"
        print("✅ 续期成功（续期弹窗已关闭）")
        shot(page, "08_renew_success")
        # 续期成功后页面可能短暂出现成功 toast；在刷新前先抓取
        success_toast = capture_success_toast(page)
        if success_toast:
            renewal["prompt_after"] = success_toast
        # 等页面数据刷新，再读取最新到期时间
        page.wait_for_timeout(2500)
        try:
            goto_with_retry(page, DASHBOARD_URL)
            wait_dashboard_ready(page, timeout=45)
        except Exception as e:
            print(f"  ⚠️ 续期后刷新 Dashboard 异常: {e}")
        try:
            after = collect_dashboard(page)
            after_sub = after.get("subscription") or {}
            renewal["after_due"] = after_sub.get("freeRenewalDueAt")
            new_status = after_sub.get("status")
            if new_status:
                renewal["message"] = f"续期成功（当前套餐状态：{new_status}）"
            # 若弹窗关闭但数据仍显示 grace_period，补充标记但不判失败
            if new_status == "grace_period":
                renewal["message"] += "，等待后端状态刷新"
        except Exception as e:
            new_status = ""
            print(f"  ℹ️ 续期后读取套餐信息失败: {e}")

        # 抓取“续期后页面提示”：通常是续期横幅消失 / 不再有续期提示
        if not renewal.get("prompt_after"):
            try:
                btn_after, in_dialog_after, prompt_after = find_renew_trigger(page)
                if prompt_after:
                    renewal["prompt_after"] = prompt_after
                elif btn_after is not None:
                    renewal["prompt_after"] = "页面仍显示续期按钮（续期可能尚未生效）"
                elif new_status == "grace_period":
                    renewal["prompt_after"] = "页面仍处于宽限期"
                else:
                    renewal["prompt_after"] = "无续期提示（套餐已恢复正常）"
            except Exception as e:
                print(f"  ℹ️ 读取续期后页面提示失败: {e}")
                renewal["prompt_after"] = "无续期提示（套餐已恢复正常）"
    else:
        renewal["error"] = err or "续期失败"
        renewal["message"] = f"续期失败：{renewal['error']}"
        print(f"❌ {renewal['message']}")
        shot(page, "08_renew_failed")
        # 关闭弹窗，避免影响后续操作
        try:
            if page.locator("#renew-dialog").count() > 0 and page.locator("#renew-dialog").first.is_visible():
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
        except Exception:
            pass


# ==================== 部署状态 / 启动 ====================
def pick_state(dep: dict, resources: dict) -> str:
    lifecycle = str(dep.get("lifecycleState") or "").lower()
    state = ""
    if isinstance(resources, dict):
        state = str(resources.get("state") or "").lower()
    # 实时接口比页面数据更新：运行/启动/停止中等状态直接采用
    if state in ("running", "starting", "stopping", "installing"):
        return state
    # 已停用（suspended）优先于 stopped：站点界面也是这么显示的
    if lifecycle == "suspended":
        return "suspended"
    if state == "stopped":
        return "stopped"
    if state:
        return state
    return infer_status_from_label(dep.get("status_label") or "")


def resources_ok(res: dict) -> bool:
    return bool(
        isinstance(res, dict)
        and res.get("ok")
        and isinstance(res.get("body"), dict)
        and "state" in res["body"]
    )


def get_state_via_api(page, dep_id: str) -> tuple:
    """返回 (resources_dict, ok, error)。resources_dict 是 /resources 的 body。"""
    res = fetch_deployment_resources(page, dep_id)
    if resources_ok(res):
        return res["body"], True, ""
    err = ""
    if isinstance(res, dict):
        err = res.get("error") or ""
        body = res.get("body")
        if isinstance(body, dict):
            err = body.get("error") or body.get("message") or err
    return {}, False, err or "无法读取部署实时状态"


def get_allocation_texts(dep: dict, resources: dict) -> dict:
    """整理用于展示的资源信息（优先用 API 数据，失败时用列表单元格）。"""
    out = {}
    cells = dep.get("cells") or []
    row_uptime = cells[2] if len(cells) > 2 else ""
    row_backup = cells[3] if len(cells) > 3 else ""
    row_memory = cells[4] if len(cells) > 4 else ""
    row_cpu = cells[5] if len(cells) > 5 else ""
    row_storage = cells[6] if len(cells) > 6 else ""

    out["uptime"] = row_uptime or "-"
    out["backup"] = row_backup or "-"
    out["memory"] = row_memory or "-"
    out["cpu"] = row_cpu or "-"
    out["storage"] = row_storage or "-"

    if isinstance(resources, dict) and resources:
        try:
            uptime = resources.get("uptime")
            if uptime and float(uptime) > 0:
                out["uptime"] = fmt_uptime_ms(uptime)
        except Exception:
            pass
        try:
            mem = resources.get("memoryBytes")
            ram_mb = dep.get("allocatedRamMB")
            if mem is not None:
                out["memory"] = (
                    f"{fmt_bytes(mem)} / {ram_mb} MB" if ram_mb else fmt_bytes(mem)
                )
        except Exception:
            pass
        try:
            cpu_abs = resources.get("cpuAbsolute")
            cpu_pct = dep.get("allocatedCpuPct")
            if cpu_abs is not None:
                used = float(cpu_abs) * 100.0
                out["cpu"] = (
                    f"{used:.1f}% / {cpu_pct:g}%" if cpu_pct is not None else f"{used:.1f}%"
                )
        except Exception:
            pass
        try:
            disk = resources.get("diskBytes")
            storage_mb = dep.get("allocatedStorageMB")
            if disk is not None:
                out["storage"] = (
                    f"{fmt_bytes(disk)} / {storage_mb} MB"
                    if storage_mb
                    else fmt_bytes(disk)
                )
        except Exception:
            pass
    return out


def find_start_button(page):
    """在部署详情页头部找到可点击的 Start 按钮。"""
    # 部署布局中的电源按钮组；优先头部区域，退化到所有 .pgroup
    groups = page.locator(".dep-head .pgroup")
    try:
        if groups.count() == 0:
            groups = page.locator(".pgroup")
    except Exception:
        groups = page.locator(".pgroup")
    candidates = []
    try:
        group_count = min(groups.count(), 5)
    except Exception:
        group_count = 0
    for gi in range(group_count):
        group = groups.nth(gi)
        try:
            if not group.is_visible():
                continue
        except Exception:
            continue
        btns = group.locator("button:not(.pb-more)")
        try:
            count = min(btns.count(), 10)
        except Exception:
            count = 0
        for i in range(count):
            b = btns.nth(i)
            try:
                if not b.is_visible() or not b.is_enabled():
                    continue
                text = normalize_text(b.inner_text())
                title = normalize_text(b.get_attribute("title") or b.get_attribute("aria-label") or "")
                label = text or title
                candidates.append((b, label))
            except Exception:
                continue

    if not candidates:
        return None

    # 优先匹配「启动 / Start」文案
    for b, label in candidates:
        if label and START_LABEL_HINTS.search(label):
            return b
    # 停止状态下通常只会渲染出唯一的 Start 按钮
    if len(candidates) == 1:
        return candidates[0][0]
    return None


def wait_resources_state(page, dep_id: str, target_states: set, timeout: int) -> tuple:
    """轮询 /resources，等待状态进入 target_states。返回 (state, resources, ok)。"""
    deadline = time.time() + timeout
    last = ({}, False)
    while time.time() < deadline:
        res, ok, _ = get_state_via_api(page, dep_id)
        last = (res, ok)
        state = str((res or {}).get("state") or "").lower()
        if ok and state in target_states:
            return state, res, ok
        time.sleep(1.5)
    state = str((last[0] or {}).get("state") or "").lower()
    return state, last[0], last[1]


def _wait_detail_ready(page) -> bool:
    try:
        page.wait_for_timeout(1200)
        try:
            page.locator(".dep-head").first.wait_for(state="visible", timeout=30000)
        except Exception:
            page.locator(".dep-shell").first.wait_for(state="visible", timeout=15000)
        page.wait_for_timeout(600)
        return True
    except Exception:
        return False


def open_deployment_detail(page, dep: dict) -> bool:
    href = dep.get("href") or f"/dash/deployments/{dep.get('id')}"
    url = urljoin(DASHBOARD_URL + "/", href.lstrip("/")) if href.startswith("/") else href
    # 为稳妥，统一使用站点当前 origin 的 /dash/deployments/{id}
    dep_id = dep.get("id")
    if dep_id:
        url = f"{SITE_URL}/dash/deployments/{dep_id}"

    # 按要求优先在 Dashboard 上点击服务器名称链接进入详情页
    cur_path = urlparse(page.url).path or ""
    on_dashboard = cur_path.startswith("/dash") and "/deployments/" not in cur_path
    if dep_id and on_dashboard:
        try:
            link = page.locator(f'a[href="/dash/deployments/{dep_id}"]').first
            if link.count() > 0 and link.is_visible():
                print(f"  ➡️ 点击部署名称进入详情页: {dep.get('name') or dep_id}")
                if visual_click_locator(page, link):
                    deadline = time.time() + 20
                    while time.time() < deadline:
                        if f"/dash/deployments/{dep_id}" in (page.url or ""):
                            if _wait_detail_ready(page):
                                return True
                            break
                        page.wait_for_timeout(300)
        except Exception as e:
            print(f"  ℹ️ 点击部署名称进入详情页失败，改用直接跳转: {e}")

    print(f"  ➡️ 打开部署详情页: {url}")
    try:
        goto_with_retry(page, url)
    except Exception as e:
        print(f"  ⚠️ 打开详情页异常: {e}")
        return False
    return _wait_detail_ready(page)


def start_deployment_if_needed(page, dep: dict) -> None:
    """对单个部署：读取状态，必要时在详情页点击 Start。会原地修改 dep。"""
    dep_id = str(dep.get("id") or "")
    if not dep_id:
        dep.update({"status_key": "unknown", "action": "无法处理", "action_result": "缺少部署 ID", "error": "缺少部署 ID"})
        return
    if dep.get("lifecycleState") is None:
        # 页面数据里没有，打开详情补全
        dep["_need_detail_for_info"] = True

    res, ok, err = get_state_via_api(page, dep_id)
    state_key = pick_state(dep, res)
    dep["status_key"] = state_key
    dep["resources"] = res if isinstance(res, dict) else {}
    dep["status_display"] = get_allocation_texts(dep, res) if res else get_allocation_texts(dep, {})
    dep["error"] = ""

    # 正在启动的部署：观察一段时间，尽量给出最终状态
    if state_key == "starting":
        print(f"  ⏳ {dep.get('name') or dep_id} 正在启动，等待状态变化…")
        st, res2, ok2 = wait_resources_state(
            page, dep_id, {"running", "stopped", "suspended"}, min(30, START_WAIT_SECONDS)
        )
        if ok2:
            dep["resources"] = res2
            dep["status_display"] = get_allocation_texts(dep, res2)
            state_key = pick_state(dep, res2)
        if state_key == "running":
            dep["status_key"] = "running"
            dep["action"] = "无需操作"
            dep["action_result"] = "部署正在运行，状态正常"
        else:
            dep["status_key"] = state_key
            dep["action"] = "等待"
            dep["action_result"] = "部署仍在启动中"
        return

    if state_key == "running":
        dep["action"] = "无需操作"
        dep["action_result"] = "部署正在运行，状态正常"
        print(f"  ✅ {dep.get('name') or dep_id}: running")
        return

    if state_key in ("stopping", "installing"):
        print(f"  ⏳ {dep.get('name') or dep_id} 处于 {state_key}，等待状态稳定…")
        st, res2, ok2 = wait_resources_state(
            page, dep_id, {"stopped", "running", "suspended"}, min(30, START_WAIT_SECONDS)
        )
        if ok2:
            dep["resources"] = res2
            dep["status_display"] = get_allocation_texts(dep, res2)
            state_key = pick_state(dep, res2)
        if state_key in ("stopping", "installing"):
            dep["status_key"] = state_key
            dep["action"] = "等待"
            dep["action_result"] = f"部署处于{STATUS_ZH.get(state_key, state_key)}，暂未操作"
            return

    # 需要启动（stopped / suspended / unknown）
    print(f"  🔎 {dep.get('name') or dep_id}: {STATUS_ZH.get(state_key, state_key)}，进入详情页检查启动按钮…")
    if not open_deployment_detail(page, dep):
        dep["status_key"] = state_key
        dep["action"] = "打开详情页失败"
        dep["action_result"] = "无法打开部署详情页"
        dep["error"] = "无法打开部署详情页"
        shot(page, f"09_detail_failed_{dep_id[-6:]}")
        return

    # 详情页数据：补全 lifecycleState / suspendReason
    try:
        decoded = fetch_sveltekit_data(page, f"/dash/deployments/{dep_id}")
        detail_info = find_deployment_info(decoded, dep_id) if decoded.get("ok") else None
        if detail_info:
            for k in (
                "lifecycleState",
                "suspendReason",
                "allocatedRamMB",
                "allocatedCpuPct",
                "allocatedStorageMB",
                "name",
            ):
                if detail_info.get(k) is not None:
                    dep[k] = detail_info.get(k)
        res_in_data = find_resources_in_data(decoded) if decoded.get("ok") else None
        if res_in_data:
            dep["resources_data"] = res_in_data
    except Exception as e:
        print(f"  ℹ️ 读取详情页数据失败: {e}")

    # 页面数据解码失败时，用详情页状态文案兜底
    if not dep.get("lifecycleState"):
        try:
            lbl = page.locator(".dep-head .status").first.inner_text(timeout=3000)
            if lbl:
                dep["status_label"] = normalize_text(lbl)
        except Exception:
            pass

    # 再次读取实时状态（以详情页上下文请求）
    res2, ok2, err2 = get_state_via_api(page, dep_id)
    if ok2:
        dep["resources"] = res2
        state_key = pick_state(dep, res2)
    dep["status_key"] = state_key
    dep["status_display"] = get_allocation_texts(dep, dep.get("resources") or {})
    shot(page, f"09_detail_{dep_id[-6:]}")

    if str(dep.get("lifecycleState") or "").lower() == "suspended":
        # 已停用的部署通常没有可点击的 Start；仍尝试寻找一段时间
        wait_btn_timeout = 3
    else:
        # 详情页的电源按钮依赖前端资源状态加载，给它一点时间出现
        wait_btn_timeout = 15
    btn = None
    btn_deadline = time.time() + wait_btn_timeout
    while time.time() < btn_deadline:
        btn = find_start_button(page)
        if btn is not None:
            break
        page.wait_for_timeout(1000)

    if btn is None:
        if str(dep.get("lifecycleState") or "").lower() == "suspended":
            dep["action"] = "无法启动"
            dep["action_result"] = "部署处于已停用状态，详情页没有可用的启动按钮（需先续期 / 等待恢复）"
        else:
            dep["action"] = "未找到启动按钮"
            dep["action_result"] = "详情页未找到可点击的启动按钮（可能无权限或状态已变化）"
        print(f"  ⚠️ {dep['action_result']}")
        return

    label = ""
    try:
        label = normalize_text(btn.inner_text()) or normalize_text(btn.get_attribute("title") or "")
    except Exception:
        pass
    print(f"  🚀 点击启动按钮: {label or '(icon)'}")
    if not visual_click_locator(page, btn):
        dep["action"] = "点击启动失败"
        dep["action_result"] = "点击启动按钮失败"
        dep["error"] = dep["action_result"]
        return

    dep["action"] = "已点击启动"
    print("  ⏳ 等待部署启动…")
    # 只等待状态真正变为 starting / running；若启动被拒绝，会在超时后保持 stopped
    st, res3, ok3 = wait_resources_state(
        page, dep_id, {"running", "starting"}, START_WAIT_SECONDS
    )
    if ok3:
        dep["resources"] = res3
        dep["status_display"] = get_allocation_texts(dep, res3)
        dep["status_key"] = pick_state(dep, res3)
    if dep["status_key"] == "running":
        dep["action_result"] = "已点击启动按钮，当前状态：运行中 ✅"
    elif dep["status_key"] == "starting":
        dep["action_result"] = "已点击启动按钮，当前状态：启动中（请稍后复查）"
    else:
        dep["action_result"] = (
            f"已点击启动按钮，但当前状态仍为：{STATUS_ZH.get(dep['status_key'], dep['status_key'])}"
        )
        dep["error"] = dep["action_result"]
        # 尝试从页面读取错误提示
        try:
            msg = page.evaluate(
                """() => {
                    const sels = ['[role="alert"]', '.msg.err', '.bd-note.err', '.toast', '.banner.err'];
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            const r = el.getBoundingClientRect();
                            if (!r || r.width <= 0 || r.height <= 0) continue;
                            const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (t && t.length >= 3 && t.length <= 300) return t;
                        }
                    }
                    return '';
                }"""
            )
            if msg:
                dep["error"] = str(msg)[:300]
                dep["action_result"] += f"（页面提示：{dep['error']}）"
        except Exception:
            pass
    shot(page, f"10_start_result_{dep_id[-6:]}")
    print(f"  {dep['action_result']}")


# ==================== 消息美化与落盘 ====================
def format_wechat_message(result: dict, beijing_time_str: str) -> str:
    lines = []
    lines.append("🖥️ Bot-Hosting.net 自动巡检报告")
    lines.append(f"⏰ 检查时间：{beijing_time_str}（北京时间）")
    lines.append("")

    login = result.get("login") or {}
    if not login.get("ok"):
        lines.append(f"❌ 登录失败：{login.get('error') or '未知错误'}")
        lines.append("")
        return "\n".join(lines)

    manual_renew_url = f"{SITE_URL}/dash/billings"
    renewal = result.get("renewal") or {}
    if renewal.get("prompt_before"):
        lines.append("📢 续期前页面提示：")
        lines.append(str(renewal["prompt_before"]))
        lines.append("")

    sub = result.get("subscription") or {}
    tier = ""
    status = ""
    if sub:
        tier = str(sub.get("accountTier") or sub.get("tier") or "-")
        status = str(sub.get("status") or "-")
        status_zh = {
            "active": "正常",
            "grace_period": "宽限期（需要续期）",
            "pending_cancellation": "待取消",
            "past_due": "已逾期",
            "canceled": "已取消",
        }.get(status, status)
        lines.append(f"📦 账号套餐：{tier}（状态：{status_zh}）")
        if sub.get("freeRenewalDueAt"):
            lines.append(f"📅 免费续期截止：{fmt_datetime_beijing(sub.get('freeRenewalDueAt'))}（北京时间）")
        if sub.get("freeRenewalOpensAt"):
            opens_value = sub.get("freeRenewalOpensAt")
            opens_hours = hours_until(opens_value)
            if opens_hours is None:
                unlock_state = ""
            elif opens_hours <= 0:
                unlock_state = "已解锁"
            elif opens_hours < 1:
                unlock_state = f"约 {max(1, int(round(opens_hours * 60)))} 分钟后解锁"
            elif opens_hours < 24:
                unlock_state = f"约 {int(round(opens_hours))} 小时后解锁"
            else:
                unlock_state = f"约 {opens_hours / 24:.1f} 天后解锁"
            if unlock_state:
                lines.append(
                    f"🔓 续期按钮解锁：{fmt_datetime_beijing(opens_value)}（北京时间，{unlock_state}）"
                )
            else:
                lines.append(f"🔓 续期按钮解锁：{fmt_datetime_beijing(opens_value)}（北京时间）")
        if sub.get("gracePeriodEndsAt"):
            lines.append(f"⚠️ 宽限期截止：{fmt_datetime_beijing(sub.get('gracePeriodEndsAt'))}（北京时间）")
    else:
        lines.append("📦 账号套餐：未能读取（页面数据结构可能变化）")

    manual_link_shown = False
    if renewal.get("detected"):
        if renewal.get("success"):
            lines.append("🔄 续期：检测到免费套餐续期提示 → 已点击「续期 4 天」→ ✅ 续期成功")
            before_due = renewal.get("before_due")
            after_due = renewal.get("after_due")
            if before_due and after_due:
                if str(before_due) != str(after_due):
                    lines.append(
                        f"   到期时间：{fmt_datetime_beijing(before_due)} → "
                        f"{fmt_datetime_beijing(after_due)}"
                    )
                else:
                    lines.append(f"   到期时间：{fmt_datetime_beijing(after_due)}")
            elif after_due or before_due:
                lines.append(f"   到期时间：{fmt_datetime_beijing(after_due or before_due)}")
            if renewal.get("prompt_after"):
                lines.append(f"   📢 续期后页面提示：{renewal['prompt_after']}")
        elif renewal.get("error"):
            error_text = str(renewal.get("error"))
            lines.append(f"🔄 续期：检测到续期提示，但 ❌ {error_text}")
            if is_auto_renew_blocked(error_text):
                lines.append("   ⚠️ 站点明确禁止脚本自动续期，请在你自己浏览器中手动续期；续期后部署会自动恢复。")
            lines.append(f"   🔗 手动续期入口：{manual_renew_url}")
            manual_link_shown = True
        else:
            lines.append("🔄 续期：检测到续期提示（未执行）")
    else:
        lines.append("🔄 续期：未检测到「续期 4 天」提示，跳过续期")

    # 自动续期不可用时，尽量在免费套餐到期前提醒；宽限期内也提醒手动续期
    if tier.lower() == "free" and not renewal.get("success") and not manual_link_shown:
        due_hours = hours_until(sub.get("freeRenewalDueAt")) if sub else None
        if status == "grace_period" or (due_hours is not None and due_hours <= 48):
            lines.append(
                f"⏰ 续期提醒：请在你自己浏览器中手动续期（续期后部署会自动恢复）：{manual_renew_url}"
            )

    lines.append("")

    deps = result.get("deployments") or []
    if not deps:
        lines.append("🖥️ 部署列表：未找到任何部署（或未能读取）")
    else:
        lines.append(f"🖥️ 部署状态（共 {len(deps)} 个）：")
        for idx, dep in enumerate(deps, 1):
            name = dep.get("name") or dep.get("id") or "未命名部署"
            lines.append("")
            lines.append(f"{idx}. {name}")
            if dep.get("subtitle"):
                lines.append(f"   类型：{dep['subtitle']}")
            status_key = dep.get("status_key") or "unknown"
            status_zh = STATUS_ZH.get(status_key, status_key)
            emoji = {
                "running": "🟢",
                "starting": "🟡",
                "stopping": "🟡",
                "installing": "🟡",
                "stopped": "⚪",
                "suspended": "🔴",
            }.get(status_key, "⚪")
            lines.append(f"   状态：{status_zh} {emoji}")
            disp = dep.get("status_display") or {}
            lines.append(f"   运行时长：{disp.get('uptime', '-')}")
            lines.append(f"   最近备份：{disp.get('backup', '-')}")
            lines.append(f"   内存：{disp.get('memory', '-')}")
            lines.append(f"   CPU：{disp.get('cpu', '-')}")
            lines.append(f"   存储：{disp.get('storage', '-')}")
            action = dep.get("action") or "无需操作"
            action_result = dep.get("action_result") or ""
            if action == "无需操作":
                lines.append(f"   操作：✅ {action_result or '状态正常'}")
            else:
                lines.append(f"   操作：{action}｜{action_result}")
            if dep.get("error") and dep.get("error") not in action_result:
                lines.append(f"   备注：{dep['error']}")

    errors = result.get("errors") or []
    if errors:
        lines.append("")
        lines.append("⚠️ 其他提示：")
        for e in errors:
            lines.append(f"- {e}")

    return "\n".join(lines)


def save_result_files(result: dict, message: str):
    """将 JSON 与可读文本落盘，随 GitHub Actions artifact 上传。"""
    try:
        json_path = os.path.join(SCREENSHOT_DIR, "bothosting_result.json")
        txt_path = os.path.join(SCREENSHOT_DIR, "bothosting_result.txt")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, default=str)
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(message)
        print(f"📝 结果已保存: {json_path} / {txt_path}")
    except Exception as e:
        print(f"⚠️ 保存结果文件失败: {e}")


# ==================== 看门狗 ====================
def _start_watchdog() -> threading.Timer:
    """超时后强杀浏览器并退出，避免静默卡死"""

    def _boom():
        print(f"\n⏰ 看门狗触发：脚本运行超过 {WATCHDOG_SECONDS}s，强制中止！", flush=True)
        try:
            if SB_CONTROL is not None:
                SB_CONTROL.quit()
        except Exception:
            pass
        try:
            stop_x11_video()
        except Exception:
            pass
        try:
            send_wechat(
                f"❌ Bot-Hosting 自动巡检脚本超时中止\n\n运行超过 {WATCHDOG_SECONDS}s 仍无结果。\n"
                f"⏰ 北京时间：{get_beijing_time_str()}"
            )
        except Exception:
            pass
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(3)

    t = threading.Timer(WATCHDOG_SECONDS, _boom)
    t.daemon = True
    t.start()
    return t


# ==================== 主流程 ====================
def main():
    run_start_ts = time.time()
    beijing_now = get_beijing_time_str()
    print(f"⏰ 开始运行（北京时间）：{beijing_now}")

    if not ACCOUNT_USER or not ACCOUNT_PASS:
        msg = "❌ Bot-Hosting 脚本未配置账号，请设置 BOTHOSTING_USER / BOTHOSTING_PASS"
        print(msg)
        send_wechat(f"{msg}\n⏰ 北京时间：{beijing_now}")
        sys.exit(2)

    _use_seleniumbase = BROWSER_ENGINE in ("seleniumbase", "sb", "uc")
    _use_camoucat = BROWSER_ENGINE in ("camoucat", "camoufox", "fox")
    if _use_camoucat:
        if CamoucatBrowser is None:
            msg = "❌ 未安装 Camoucat，请先 pip install -r requirements.txt"
            print(msg)
            send_wechat(f"{msg}\n⏰ 北京时间：{beijing_now}")
            sys.exit(2)
    elif not _use_seleniumbase:
        if cloak_launch is None:
            msg = "❌ 未安装 CloakBrowser，请先 pip install -r requirements.txt"
            print(msg)
            send_wechat(f"{msg}\n⏰ 北京时间：{beijing_now}")
            sys.exit(2)
        if not CLOAKBROWSER_LICENSE_KEY:
            msg = (
                "❌ 未配置 CLOAKBROWSER_LICENSE_KEY：请到 https://cloakbrowser.dev/free "
                "免费申请后写入 .env；或设 BROWSER_ENGINE=seleniumbase 并配置 PROXY_SERVER 使用免 Key 备选引擎"
            )
            print(msg)
            send_wechat(f"{msg}\n⏰ 北京时间：{beijing_now}")
            sys.exit(2)
    elif _use_seleniumbase and (sb_cdp is None or sync_playwright is None):
        msg = "❌ SeleniumBase 备选引擎缺少依赖，请先 pip install -r requirements.txt"
        print(msg)
        send_wechat(f"{msg}\n⏰ 北京时间：{beijing_now}")
        sys.exit(2)

    result = {
        "login": {"ok": False, "error": ""},
        "subscription": {},
        "renewal": {},
        "deployments": [],
        "errors": [],
    }
    page = None
    video_ok = False
    fatal_exc = None
    videos = []

    def _on_dialog(dialog):
        try:
            print(f"  💬 原生弹窗: {dialog.message}")
            DIALOG_MESSAGES.append(str(dialog.message))
            dialog.accept()
        except Exception:
            pass

    try:
        with cloakbrowser_session(_on_dialog) as (page, video_ok):
            # 1) 登录
            login_ok, login_err = login(page)
            result["login"] = {"ok": login_ok, "error": login_err}
            if not login_ok:
                result["errors"].append(login_err)
                shot(page, "04_login_failed")
                print(f"❌ 登录失败：{login_err}")
            else:
                # 2) 进入 Dashboard
                print(f"📊 打开控制台: {DASHBOARD_URL}")
                try:
                    goto_with_retry(page, DASHBOARD_URL)
                except Exception as e:
                    print(f"⚠️ 打开控制台异常: {e}")
                    result["errors"].append(f"打开控制台异常: {e}")
                page.wait_for_timeout(2000)
                if "/login" in (urlparse(page.url).path or ""):
                    result["login"] = {"ok": False, "error": "登录会话已过期，无法访问 Dashboard"}
                    result["errors"].append("登录会话已过期")
                    shot(page, "05_dashboard_login_required")
                elif not wait_dashboard_ready(page, timeout=60):
                    result["errors"].append("Dashboard 未能加载出部署区块")
                    shot(page, "05_dashboard_failed")
                else:
                    shot(page, "05_dashboard")
                    initial = collect_dashboard(page)
                    if initial.get("subscription"):
                        result["subscription"] = initial["subscription"]
                    if initial.get("error"):
                        result["errors"].append(initial["error"])

                    # 3) 先检查 Dashboard 的宽限期续期提示
                    handle_renewal(page, result, result.get("subscription") or {})
                    renewal = result.get("renewal") or {}
                    if renewal.get("error"):
                        result["errors"].append(f"续期：{renewal['error']}")

                    # 3b) Dashboard 没有触发续期时，到 Billing 页面检查免费套餐续期按钮。
                    #     免费套餐的续期入口在 Billing 的 plan strip，按钮在到期前 3 天解锁；
                    #     Dashboard 横幅只在到期后的宽限期才出现，只看 Dashboard 会漏续期。
                    current_sub = result.get("subscription") or {}
                    is_free = str(current_sub.get("accountTier") or "").lower() == "free"
                    has_deployments = bool(initial.get("deployments"))
                    has_renewal_cycle = bool(
                        current_sub.get("freeRenewalDueAt")
                        or current_sub.get("status") == "grace_period"
                    )
                    can_check_billing = (
                        is_free
                        and has_deployments
                        and has_renewal_cycle
                        and not current_sub.get("adminOverride")
                    )
                    billing_attempted = False
                    billing_loaded = False
                    if can_check_billing and not renewal.get("success") and not renewal.get("attempted"):
                        billing_attempted = True
                        try:
                            billing_loaded = open_billing_page(page, timeout=30)
                            if billing_loaded:
                                billing_before = collect_billing(page)
                                if billing_before.get("subscription"):
                                    result["subscription"] = billing_before["subscription"]
                                btn_before = billing_before.get("button") or {}
                                renewal["billing_button_before"] = btn_before
                                if btn_before.get("found"):
                                    print(
                                        f"💳 Billing 续期按钮（续期前）："
                                        f"{btn_before.get('label') or btn_before.get('kind')} "
                                        f"(enabled={btn_before.get('enabled')})"
                                    )
                                    state_word = "已解锁" if btn_before.get("enabled") else "冷却中"
                                    if not renewal.get("prompt_before"):
                                        renewal["prompt_before"] = (
                                            f"Billing 续期按钮：{btn_before.get('label') or btn_before.get('kind')}"
                                            f"（{state_word}）"
                                        )
                                    if not btn_before.get("enabled"):
                                        # 有续期入口但尚未到解锁时间：记录为“检测到提示但未执行”
                                        renewal["detected"] = True
                                # 只有按钮已解锁（或发现可点击的续期入口）才执行续期
                                if btn_before.get("enabled") or find_renew_trigger(page)[0] is not None:
                                    handle_renewal(
                                        page,
                                        result,
                                        result.get("subscription") or {},
                                        reset=False,
                                        source="billing",
                                    )
                                    renewal = result.get("renewal") or renewal
                                    if renewal.get("error"):
                                        result["errors"].append(f"续期：{renewal['error']}")
                            else:
                                result["errors"].append("Billing 页面未能加载出免费套餐续期按钮")
                        except Exception as e:
                            print(f"  ⚠️ Billing 续期检查异常: {e}")
                            result["errors"].append(f"Billing 续期检查异常: {e}")

                    # 3c) 续期成功后，抓取 Billing 页续期后的按钮/套餐状态；
                    #     这一步也能把“续期后页面提示”与“续期前”区分开。
                    renewal = result.get("renewal") or {}
                    if renewal.get("success"):
                        try:
                            billing_attempted = True
                            if open_billing_page(page, timeout=30):
                                billing_loaded = True
                                billing_after = collect_billing(page)
                                if billing_after.get("subscription"):
                                    result["subscription"] = billing_after["subscription"]
                                    if not renewal.get("after_due"):
                                        renewal["after_due"] = billing_after["subscription"].get("freeRenewalDueAt")
                                btn_after = billing_after.get("button") or {}
                                renewal["billing_button_after"] = btn_after
                                if btn_after.get("found"):
                                    print(
                                        f"💳 Billing 续期按钮（续期后）："
                                        f"{btn_after.get('label') or btn_after.get('kind')} "
                                        f"(enabled={btn_after.get('enabled')})"
                                    )
                                    label_after = btn_after.get("label") or ""
                                    if label_after and (
                                        not renewal.get("prompt_after")
                                        or renewal.get("prompt_after") == "无续期提示（套餐已恢复正常）"
                                    ):
                                        state_after = "已解锁" if btn_after.get("enabled") else "冷却中"
                                        renewal["prompt_after"] = (
                                            f"Billing 续期按钮：{label_after}（{state_after}）"
                                        )
                        except Exception as e:
                            print(f"  ⚠️ 续期后读取 Billing 页面异常: {e}")

                    # 回到 Dashboard 并重新收集部署列表
                    if billing_attempted or renewal.get("success"):
                        try:
                            goto_with_retry(page, DASHBOARD_URL)
                            wait_dashboard_ready(page, timeout=60)
                        except Exception as e:
                            print(f"  ⚠️ 续期后回到 Dashboard 异常: {e}")
                    # 如果刚才续期流程已经把页面刷新过，这里确保拿到最新订阅信息
                    fresh = collect_dashboard(page)
                    # 续期成功后，原先 suspended 的部署可能需要几秒到几十秒才会被后端恢复；
                    # 在进入详情页尝试 Start 之前先等待 lifecycleState 更新（最多 30s）。
                    if result["renewal"].get("success"):
                        initial_suspended = {
                            str(d.get("id"))
                            for d in (initial.get("deployments") or [])
                            if str(d.get("lifecycleState") or "").lower() == "suspended"
                            and d.get("id") is not None
                        }
                        if initial_suspended:
                            print(
                                f"⏳ 续期成功，等待 {len(initial_suspended)} 个已停用部署自动恢复…"
                            )
                            deadline = time.time() + 30
                            while time.time() < deadline:
                                current_suspended = {
                                    str(d.get("id"))
                                    for d in (fresh.get("deployments") or [])
                                    if str(d.get("lifecycleState") or "").lower() == "suspended"
                                    and d.get("id") is not None
                                }
                                if not (initial_suspended & current_suspended):
                                    break
                                page.wait_for_timeout(3000)
                                fresh = collect_dashboard(page)
                    fresh_sub = fresh.get("subscription")
                    if fresh_sub:
                        current_sub = result.get("subscription") or {}
                        cur_due_dt = parse_datetime_utc(current_sub.get("freeRenewalDueAt"))
                        fresh_due_dt = parse_datetime_utc(fresh_sub.get("freeRenewalDueAt"))
                        # Dashboard 数据可能短暂滞后：如果 Billing 页面读到的到期时间更晚，
                        # 则保留 Billing 的订阅信息，避免报告又显示回旧到期时间。
                        if cur_due_dt and fresh_due_dt and fresh_due_dt < cur_due_dt:
                            pass
                        else:
                            result["subscription"] = fresh_sub
                        final_sub = result.get("subscription") or {}
                        if result["renewal"]:
                            result["renewal"]["after_due"] = final_sub.get("freeRenewalDueAt")
                    deps = fresh.get("deployments") or []
                    if not deps:
                        result["errors"].append("Dashboard 中未找到任何部署")
                    shot(page, "06_dashboard_deployments")

                    # 4) 逐个检查部署；对需要启动的进入详情页点击 Start
                    for idx, dep in enumerate(deps[:MAX_DEPLOYMENTS], 1):
                        dep = dict(dep)
                        dep["status_key"] = "unknown"
                        dep["action"] = "无需操作"
                        dep["action_result"] = ""
                        dep["error"] = ""
                        dep["status_display"] = get_allocation_texts(dep, {})
                        print(f"\n🔎 [{idx}/{min(len(deps), MAX_DEPLOYMENTS)}] {dep.get('name') or dep.get('id')}")
                        try:
                            start_deployment_if_needed(page, dep)
                        except Exception as e:
                            dep["error"] = str(e)
                            dep["action"] = "处理异常"
                            dep["action_result"] = f"处理部署时异常：{e}"
                            print(f"  ❌ {dep['action_result']}")
                            shot(page, f"11_deploy_error_{idx}")
                        result["deployments"].append(dep)

                        # 回到 Dashboard，准备处理下一个
                        if idx < min(len(deps), MAX_DEPLOYMENTS):
                            try:
                                goto_with_retry(page, DASHBOARD_URL)
                                wait_dashboard_ready(page, timeout=45)
                            except Exception as e:
                                print(f"  ⚠️ 返回 Dashboard 异常: {e}")

            # 收尾：给录屏一点时间
            try:
                page.wait_for_timeout(1500)
            except Exception:
                pass

    except Exception as e:
        fatal_exc = e
        print(f"❌ 运行发生异常: {e}")
        result["errors"].append(f"运行异常: {e}")
        if page is not None:
            shot(page, "99_fatal_error")
    finally:
        pass

    # 统一生成消息、保存文件并发送
    now_str = get_beijing_time_str()
    message = format_wechat_message(result, now_str)
    print("📤 即将发送的推送文本:\n" + message)
    save_result_files(result, message)
    send_wechat(message)

    videos = _SESSION_VIDEOS
    if videos:
        for v in videos:
            print(f"🎬 运行视频已生成: {v}")
    elif video_ok:
        print("ℹ️ 本次未生成视频文件（录屏被禁用或时长过短）")

    if fatal_exc is not None:
        raise fatal_exc

    login_ok = bool((result.get("login") or {}).get("ok"))
    renewal = result.get("renewal") or {}
    renewal_problem = bool(renewal.get("error")) or bool(
        renewal.get("attempted") and not renewal.get("success")
    )
    if not login_ok:
        print("❌ 登录失败：工作流以非零状态退出，便于在 GitHub Actions 里直接看到失败。")
        sys.exit(1)
    if renewal_problem:
        print("❌ 续期未成功：工作流以非零状态退出，便于在 GitHub Actions 里直接看到失败。")
        sys.exit(1)

    print("✅ Bot-Hosting 自动巡检流程结束！")


if __name__ == "__main__":
    # 自检模式：只检查录屏 ffmpeg 是否可用
    if "--check-ffmpeg" in sys.argv:
        print("=" * 60)
        print(f"Python: {sys.version.split()[0]}  Platform: {sys.platform}")
        ffmpeg = VIDEO_FFMPEG if (VIDEO_FFMPEG and os.path.isfile(VIDEO_FFMPEG)) else shutil.which("ffmpeg")
        xvfb = shutil.which("Xvfb") or shutil.which("xvfb-run")
        print(f"系统 ffmpeg: {ffmpeg or '(未找到)'}")
        print(f"ffmpeg x11grab 支持: {_ffmpeg_has_x11grab(ffmpeg) if ffmpeg else False}")
        print(f"Xvfb: {xvfb or '(未找到)'}")
        print(f"ENABLE_VIDEO: {ENABLE_VIDEO}")
        if not ENABLE_VIDEO:
            ok = False
        elif sys.platform.startswith("linux"):
            ok = bool(ffmpeg and xvfb and _ffmpeg_has_x11grab(ffmpeg))
        else:
            ok = False
        print("=" * 60)
        if ok:
            print("✅ 录屏可用（Linux X11/Xvfb + 系统 ffmpeg）")
        elif not ENABLE_VIDEO:
            print("ℹ️ ENABLE_VIDEO=false，已关闭录屏")
        else:
            print("⚠️ 录屏不可用（脚本会自动降级为只截图）")
        sys.exit(0 if ok else 1)

    _reexec_in_isolated_netns()
    _start_watchdog()
    main()
