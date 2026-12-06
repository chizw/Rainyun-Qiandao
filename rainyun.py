import logging
import os
import random
import time
import sys
import threading
import json
import hashlib
import re
import subprocess
from datetime import datetime, timedelta, timezone

# 模块级 logger：原先仅在 __main__ 中赋值，模块级函数引用会导致 NameError，
# 也使本模块无法被导入复用或测试（实测 parse_accounts() 即触发 NameError）
logger = logging.getLogger(__name__)

def _safe_int_value(value, default, name="", min_value=None):
    """整数解析失败或低于下界时回退默认值，避免误配置导致整轮签到崩溃。

    min_value 用于拦截「能解析但语义非法」的值，例如 MAX_WORKERS=0 会让
    ThreadPoolExecutor 抛错、MAX_RETRIES=-1 会让重试循环一次都不执行。
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        if value not in (None, ""):
            logger.warning(f"配置 {name}={value!r} 无效，使用默认值 {default}")
        return default
    if min_value is not None and parsed < min_value:
        logger.warning(f"配置 {name}={parsed} 小于允许下限 {min_value}，使用默认值 {default}")
        return default
    return parsed

def _safe_int_env(env_name, default, min_value=None):
    return _safe_int_value(os.getenv(env_name), default, env_name, min_value)

# 模块级配置（供导入复用与测试；语义与原 __main__ 定义保持一致）
timeout = _safe_int_env("TIMEOUT", 15000, min_value=1000) // 1000   # 等待超时（TIMEOUT 原以毫秒配置）
debug = os.getenv("DEBUG", "false").lower() == "true"
linux = os.getenv("LINUX_MODE", "true").lower() == "true" or os.path.exists("/.dockerenv")
user = os.getenv("RAINYUN_USER", "").split("|")[0]
pwd = os.getenv("RAINYUN_PASS", "").split("|")[0]

selenium_modules = None
# 并发账号会同时调用 import_selenium_modules，需串行化避免重复导入
_selenium_lock = threading.Lock()

# 通知发送是否失败：供 __main__ 判断是否以非零退出，触发工作流兜底通知
notification_failed = False

def import_selenium_modules():
    global selenium_modules
    # 双重检查加锁：并发账号同时首次调用时只导入一次
    if selenium_modules is None:
        with _selenium_lock:
            if selenium_modules is None:
                from selenium import webdriver
                from selenium.webdriver import ActionChains
                from selenium.webdriver.chrome.options import Options
                from selenium.webdriver.chrome.service import Service
                from selenium.webdriver.chrome.webdriver import WebDriver
                from selenium.webdriver.common.by import By
                from selenium.webdriver.support import expected_conditions as EC
                from selenium.webdriver.support.wait import WebDriverWait
                from selenium.common import TimeoutException

                selenium_modules = {
                    'webdriver': webdriver,
                    'ActionChains': ActionChains,
                    'Options': Options,
                    'Service': Service,
                    'WebDriver': WebDriver,
                    'By': By,
                    'EC': EC,
                    'WebDriverWait': WebDriverWait,
                    'TimeoutException': TimeoutException
                }
    return selenium_modules

def unload_selenium_modules():
    global selenium_modules
    if selenium_modules is not None:
        modules_to_remove = [
            'selenium',
            'selenium.webdriver',
            'selenium.webdriver.chrome',
            'selenium.webdriver.chrome.options',
            'selenium.webdriver.chrome.service',
            'selenium.webdriver.chrome.webdriver',
            'selenium.webdriver.common',
            'selenium.webdriver.common.by',
            'selenium.webdriver.support',
            'selenium.webdriver.support.expected_conditions',
            'selenium.webdriver.support.wait',
            'selenium.common'
        ]
        
        for module in modules_to_remove:
            if module in sys.modules:
                del sys.modules[module]
        
        selenium_modules = None

def setup_sigchld_handler():
    import signal
    
    def sigchld_handler(signum, frame):
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break
            except ChildProcessError:
                break
            except Exception:
                break
    
    if os.name == 'posix':
        signal.signal(signal.SIGCHLD, sigchld_handler)
        logger.info("已设置子进程自动回收机制")

def cleanup_zombie_processes():
    try:
        if os.name == 'posix':
            try:
                result = subprocess.run(['pgrep', '-f', 'chrome|chromedriver'], 
                                      capture_output=True, text=True, timeout=5)
                if result.stdout:
                    pids = result.stdout.strip().split('\n')
                    zombie_count = 0
                    
                    for pid in pids:
                        if pid:
                            try:
                                stat_result = subprocess.run(['ps', '-p', pid, '-o', 'stat='], 
                                                           capture_output=True, text=True, timeout=2)
                                if 'Z' in stat_result.stdout:
                                    zombie_count += 1
                            except Exception as stat_error:
                                logger.debug(f"读取进程状态失败: {stat_error}")
                    
                    if zombie_count > 0:
                        logger.info(f"检测到 {zombie_count} 个僵尸进程")
                        subprocess.run(['pkill', '-9', '-f', 'chrome.*--type='],
                                     timeout=5, stderr=subprocess.DEVNULL)
            except Exception as cleanup_error:
                logger.debug(f"僵尸进程扫描失败: {cleanup_error}")
    except Exception as e:
        logger.debug(f"僵尸进程清理失败: {e}")

def mask_username(username: str) -> str:
    """日志脱敏：短用户名不再完整暴露（原实现对 ≤6 字符的用户名直接回显全文）。"""
    if not username:
        return "***"
    if len(username) <= 6:
        return f"{username[0]}***"
    return f"{username[:3]}***{username[-3:]}"

def get_random_user_agent(account_id: str) -> str:
    import datetime
    base_date = datetime.date(2022, 3, 29)
    base_version = 100
    days_diff = (datetime.date.today() - base_date).days
    current_ver = base_version + (days_diff // 32)
    
    user_agents = [
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver}.0.0.0 Safari/537.36",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver-1}.0.0.0 Safari/537.36",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver-2}.0.0.0 Safari/537.36",
    ]
    
    account_hash = hashlib.sha256(account_id.encode()).hexdigest()
    seed = int(account_hash[:8], 16)
    rng = random.Random(seed)
    return rng.choice(user_agents)

def generate_fingerprint_script(account_id: str):
    account_hash = hashlib.sha256(account_id.encode()).hexdigest()
    seed = int(account_hash[:8], 16)
    rng = random.Random(seed)
    
    webgl_vendors = [
        ("Intel Inc.", "Intel Iris Xe Graphics"),
        ("Intel Inc.", "Intel UHD Graphics 770"),
        ("NVIDIA Corporation", "NVIDIA GeForce RTX 4070/PCIe/SSE2"),
        ("NVIDIA Corporation", "NVIDIA GeForce RTX 3060/PCIe/SSE2"),
        ("AMD", "AMD Radeon RX 7800 XT"),
    ]
    vendor, renderer = rng.choice(webgl_vendors)
    
    hardware_concurrency = rng.choice([4, 6, 8, 12, 16])
    device_memory = rng.choice([8, 16, 32])
    languages = [["zh-CN", "zh"], ["zh-CN", "en-US"]]
    language = rng.choice(languages)
    canvas_noise_seed = rng.randint(1, 1000000)
    audio_noise = rng.uniform(0.00001, 0.0001)
    plugins_length = rng.randint(0, 5)
    
    fingerprint_script = f"""
    (function() {{
        'use strict';
        
        const getParameterProxyHandler = {{
            apply: function(target, thisArg, args) {{
                const param = args[0];
                if (param === 37445) return '{vendor}';
                if (param === 37446) return '{renderer}';
                return Reflect.apply(target, thisArg, args);
            }}
        }};
        
        try {{
            const originalGetParameter = WebGLRenderingContext.prototype.getParameter;
            WebGLRenderingContext.prototype.getParameter = new Proxy(originalGetParameter, getParameterProxyHandler);
        }} catch(e) {{}}
        
        try {{
            const originalGetParameter2 = WebGL2RenderingContext.prototype.getParameter;
            WebGL2RenderingContext.prototype.getParameter = new Proxy(originalGetParameter2, getParameterProxyHandler);
        }} catch(e) {{}}
        
        const noiseSeed = {canvas_noise_seed};
        function seededRandom(seed) {{
            const x = Math.sin(seed) * 10000;
            return x - Math.floor(x);
        }}
        
        const originalToDataURL = HTMLCanvasElement.prototype.toDataURL;
        HTMLCanvasElement.prototype.toDataURL = function(type, quality) {{
            const canvas = this;
            const ctx = canvas.getContext('2d');
            if (ctx) {{
                const imageData = ctx.getImageData(0, 0, canvas.width, canvas.height);
                const data = imageData.data;
                for (let i = 0; i < data.length; i += 4) {{
                    if (seededRandom(noiseSeed + i) < 0.01) {{
                        data[i] = data[i] ^ 1;
                        data[i+1] = data[i+1] ^ 1;
                    }}
                }}
                ctx.putImageData(imageData, 0, 0);
            }}
            return originalToDataURL.apply(this, arguments);
        }};
        
        const audioNoise = {audio_noise};
        if (window.OfflineAudioContext) {{
            const originalGetChannelData = AudioBuffer.prototype.getChannelData;
            AudioBuffer.prototype.getChannelData = function(channel) {{
                const result = originalGetChannelData.call(this, channel);
                for (let i = 0; i < result.length; i += 100) {{
                    const noise = Math.sin({canvas_noise_seed} + i) * audioNoise;
                    result[i] = result[i] + noise;
                }}
                return result;
            }};
        }}
        
        Object.defineProperty(navigator, 'hardwareConcurrency', {{ get: () => {hardware_concurrency} }});
        Object.defineProperty(navigator, 'deviceMemory', {{ get: () => {device_memory} }});
        Object.defineProperty(navigator, 'languages', {{ get: () => {language} }});
        Object.defineProperty(navigator, 'language', {{ get: () => '{language[0]}' }});
        Object.defineProperty(navigator, 'plugins', {{
            get: () => {{
                return {{ length: {plugins_length}, item: () => null, namedItem: () => null, refresh: () => {{}}, [Symbol.iterator]: function* () {{}} }};
            }}
        }});
        Object.defineProperty(navigator, 'webdriver', {{ get: () => undefined }});
        window.chrome = {{ runtime: {{}}, loadTimes: function() {{}}, csi: function() {{}}, app: {{}} }};
    }})();
    """
    return fingerprint_script

def init_selenium(account_id: str, proxy: str = None):
    modules = import_selenium_modules()
    webdriver = modules['webdriver']
    Options = modules['Options']
    Service = modules['Service']
    
    ops = Options()
    ops.add_argument("--no-sandbox")
    ops.add_argument("--disable-dev-shm-usage")
    ops.add_argument("--disable-extensions")
    ops.add_argument("--disable-plugins")
    
    if proxy:
        ops.add_argument(f"--proxy-server=http://{proxy}")
        logger.info(f"浏览器已配置代理: {proxy}")
    
    user_agent = get_random_user_agent(account_id)
    ops.add_argument(f"--user-agent={user_agent}")
    logger.info(f"使用 User-Agent: {user_agent[:50]}...")
    
    if debug:
        ops.add_experimental_option("detach", True)
    
    ops.add_argument("--window-size=1920,1080")
    
    driver = None
    if linux:
        ops.add_argument("--headless")
        ops.add_argument("--disable-gpu")
        # 优先使用工作流配置/安装的路径（CHROMEDRIVER_PATH，原为死配置未被读取），
        # 其次 Docker 镜像内置路径，均不存在时由 Selenium Manager 自动管理
        chromedriver_path = os.getenv("CHROMEDRIVER_PATH", "") or "/usr/local/bin/chromedriver"
        if os.path.exists(chromedriver_path):
            logger.info(f"使用指定 ChromeDriver: {chromedriver_path}")
            service = Service(chromedriver_path)
        elif os.path.exists("/usr/bin/chromedriver"):
            logger.info("使用 Docker 镜像的 ChromeDriver: /usr/bin/chromedriver")
            service = Service("/usr/bin/chromedriver")
        else:
            logger.info("使用 Selenium Manager 自动管理 ChromeDriver")
            service = Service()
        driver = webdriver.Chrome(service=service, options=ops)
    else:
        service = Service()
        driver = webdriver.Chrome(service=service, options=ops)

    # 页面加载超时：避免 driver.get 在页面挂起时长时间阻塞（Chromium 默认可达 300 秒）
    try:
        driver.set_page_load_timeout(60)
    except Exception as timeout_error:
        logger.warning(f"设置页面加载超时失败: {timeout_error}")
    return driver

def dismiss_modal_confirm(driver, timeout):
    modules = import_selenium_modules()
    WebDriverWait = modules['WebDriverWait']
    EC = modules['EC']
    By = modules['By']
    TimeoutException = modules['TimeoutException']

    wait = WebDriverWait(driver, min(timeout, 5))
    try:
        confirm = wait.until(
            EC.element_to_be_clickable(
                (By.XPATH, "//footer[contains(@id,'modal') and contains(@id,'footer')]//button[contains(normalize-space(.), '确认')]")
            )
        )
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", confirm)
        except Exception:
            pass
        time.sleep(0.2)
        confirm.click()
        logger.info("已关闭弹窗：确认")
        time.sleep(0.5)
        return True
    except TimeoutException:
        return False
    except Exception:
        try:
            confirm = driver.find_element(By.XPATH, "//button[contains(normalize-space(.), '确认') and contains(@class,'btn')]")
            driver.execute_script("arguments[0].click();", confirm)
            logger.info("已关闭弹窗：确认")
            time.sleep(0.5)
            return True
        except Exception:
            return False

def wait_captcha_or_modal(driver, timeout):
    modules = import_selenium_modules()
    WebDriverWait = modules['WebDriverWait']
    EC = modules['EC']
    By = modules['By']
    TimeoutException = modules['TimeoutException']

    def find_visible_tcaptcha_iframe():
        try:
            iframes = driver.find_elements(By.CSS_SELECTOR, "iframe[id^='tcaptcha_iframe']")
        except Exception:
            return None
        for fr in iframes:
            try:
                if fr.is_displayed() and fr.size.get("width", 0) > 0 and fr.size.get("height", 0) > 0:
                    return fr
            except Exception:
                continue
        return None

    end_time = time.time() + min(timeout, 8)
    while time.time() < end_time:
        if dismiss_modal_confirm(driver, timeout):
            return "modal"
        try:
            iframe = find_visible_tcaptcha_iframe()
            if iframe:
                return "captcha"
        except Exception:
            pass
        time.sleep(0.3)
    return "none"

# 「可点击领取」与「已完成」文案。判定顺序必须是 done 优先：
# 「已签到」包含「签到」，若先判 claim 会导致重复点击。
CLAIM_KEYWORDS = ("领取奖励", "签到")
DONE_KEYWORDS = ("已领取", "已签到")

def classify_checkin_button(text):
    """把按钮文案归类为 claim / done / empty / unknown。

    原实现只在文案精确等于「领取奖励」时点击，其余（含空字符串）一律当作
    「今日已签到」并返回成功，造成假成功：按钮改成「签到」「立即领取奖励」
    或文本为空时，账号被报告为已签到但实际没签，也不会重试。

    返回值：
      claim   —— 尚未签到，需要点击
      done    —— 已签到，不点击
      empty   —— 文本为空，无法判断（不得判为成功）
      unknown —— 无法识别的文案（不得判为成功）
    """
    normalized = (text or "").strip()
    if not normalized:
        return "empty"
    if any(keyword in normalized for keyword in DONE_KEYWORDS):
        return "done"
    if any(keyword in normalized for keyword in CLAIM_KEYWORDS):
        return "claim"
    return "unknown"

def find_earn_element(driver):
    """多策略定位签到按钮。

    原先使用绝对路径 XPath（//*[@id="app"]/div[1]/.../span[2]/a），页面结构一变更即失效
    （雨云改版后报 no such element）。此处改为按可见文本匹配，不依赖层级结构，
    最后才回退旧绝对路径，以便兼容新旧页面。

    选择器按「精确文本 → 包含匹配 → 旧路径」排序，并排除导航/页眉/页脚，
    避免命中页面上其他含「签到」字样的无关链接（例如导航栏的「签到中心」）。
    """
    from selenium.webdriver.common.by import By
    log = logging.getLogger(__name__)
    not_nav = ("not(ancestor::nav) and not(ancestor::header) and "
               "not(ancestor::footer) and not(ancestor::aside)")
    candidates = []
    for keyword in ("领取奖励", "已领取", "已签到", "签到"):
        for tag in ("a", "button"):
            candidates.append((By.XPATH, f"//{tag}[normalize-space(.)='{keyword}' and {not_nav}]"))
    for keyword in ("领取奖励", "已领取", "已签到", "签到"):
        for tag in ("a", "button"):
            candidates.append((By.XPATH, f"//{tag}[contains(normalize-space(.), '{keyword}') and {not_nav}]"))
    candidates.append((By.XPATH,
                       '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[2]/div/div/div/div[1]/div/div[1]/div/div[1]/div/span[2]/a'))
    for by, selector in candidates:
        try:
            for element in driver.find_elements(by, selector):
                if element.is_displayed():
                    log.info(f"签到按钮定位成功，使用选择器: {selector}")
                    return element
        except Exception:
            continue
    return None

def find_login_button(driver):
    """多策略定位登录按钮。

    原实现只用绝对路径 XPath（//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button），
    与签到按钮同类脆弱：Cookie 失效需要重新登录时，登录页一改版即 TimeoutException。
    """
    from selenium.webdriver.common.by import By
    candidates = [
        (By.CSS_SELECTOR, "form button[type='submit']"),
        (By.CSS_SELECTOR, "form input[type='submit']"),
        (By.XPATH, "//form//button[contains(normalize-space(.), '登录')]"),
        (By.XPATH, "//button[contains(normalize-space(.), '登录')]"),
        (By.XPATH, "//form//button"),
        (By.XPATH, '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button'),
    ]
    for by, selector in candidates:
        try:
            for element in driver.find_elements(by, selector):
                if element.is_displayed():
                    logger.info(f"登录按钮定位成功，使用选择器: {selector}")
                    return element
        except Exception:
            continue
    return None

def dump_page_hints(driver, keywords=("领取", "奖励", "签到", "积分")):
    """页面结构诊断：只输出标签结构与关键字命中次数，不输出页面文本内容。

    原实现直接打印原始 HTML 片段。已登录页面可能含账号名、邮箱、积分等隐私数据，
    写入运行日志后对所有可查看日志的人可见，因此改为仅输出结构性信息。
    """
    log = logging.getLogger(__name__)
    try:
        html = driver.page_source or ""
        # URL 去掉查询串与片段，避免泄漏 token 等参数
        safe_url = (driver.current_url or "").split("?")[0].split("#")[0]
        log.warning(f"页面诊断 | URL: {safe_url} | HTML 长度: {len(html)}")
        for keyword in keywords:
            log.warning(f"页面诊断 | 关键字[{keyword}] 出现次数: {html.count(keyword)}")
        # 仅提取标签名与 id/class 属性，不含任何文本节点
        structures = re.findall(r'<([a-zA-Z][\w-]*)[^>]*?\b(?:id|class)="([^"]{0,60})"', html)
        seen = []
        for tag, attr in structures:
            item = f"{tag}[{attr}]"
            if item not in seen:
                seen.append(item)
            if len(seen) >= 40:
                break
        log.warning(f"页面诊断 | 结构标签(前{len(seen)}个): {', '.join(seen)}")
    except Exception as diag_error:
        log.warning(f"页面诊断输出失败: {type(diag_error).__name__}")

def save_cookies(driver, account_id):
    if not account_id:
        return
    os.makedirs("temp/cookies", exist_ok=True)
    account_hash = hashlib.sha256(account_id.encode()).hexdigest()[:16]
    cookie_path = os.path.join("temp", "cookies", f"{account_hash}.json")
    tmp_path = None

    try:
        cookies = driver.get_cookies()
        # 先写临时文件再原子替换：配置中用户名重复时，多个并发任务会写同一路径，
        # 直接用 'w' 打开会互相截断 JSON，导致下次无法加载 Cookie
        tmp_path = f"{cookie_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(cookies, f, ensure_ascii=False)
        os.replace(tmp_path, cookie_path)
        logger.info("Cookie 已保存到本地")
    except Exception as e:
        logger.warning(f"保存 Cookie 失败: {type(e).__name__}")
        try:
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

def load_cookies(driver, account_id):
    if not account_id:
        return False
    account_hash = hashlib.sha256(account_id.encode()).hexdigest()[:16]
    cookie_path = os.path.join("temp", "cookies", f"{account_hash}.json")
    
    if not os.path.exists(cookie_path):
        logger.info("未找到本地 Cookie，将使用账号密码登录")
        return False
    
    try:
        with open(cookie_path, 'r', encoding='utf-8') as f:
            cookies = json.load(f)
        
        driver.get("https://app.rainyun.com/")
        time.sleep(1)
        
        for cookie in cookies:
            if 'expiry' in cookie:
                cookie['expiry'] = int(cookie['expiry'])
            try:
                driver.add_cookie(cookie)
            except Exception:
                pass
        
        logger.info("已加载本地 Cookie")
        return True
    except Exception as e:
        logger.warning(f"加载 Cookie 失败: {e}")
        return False

def process_captcha(driver, wait, attempt=1, max_attempts=5):
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.wait import WebDriverWait
    from selenium.common.exceptions import TimeoutException
    import ICR

    try:
        wait.until(EC.presence_of_element_located((By.ID, "slideBg")))
    except TimeoutException:
        logger.info("未检测到可处理验证码内容，跳过验证码处理")
        return

    bg_bytes, sprite_bytes = download_captcha_img(driver, wait)

    positions = []
    if bg_bytes and sprite_bytes:
        try:
            positions = ICR.find_part_positions(bg_bytes, sprite_bytes, 'template')
        except Exception as ocr_error:
            logger.error(f"验证码识别异常: {ocr_error}")
    else:
        logger.error("验证码图片下载失败")

    if positions:
        logger.info(f"识别到 {len(positions)} 个图案位置")

        for i, (x, y) in enumerate(positions):
            logger.info(f"图案 {i + 1} 位于 ({int(x)}, {int(y)})")
            slideBg = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="slideBg"]')))
            style = slideBg.get_attribute("style")

            m_width = re.search(r'width:\s*([\d.]+)px', style)
            m_height = re.search(r'height:\s*([\d.]+)px', style)
            if not m_width or not m_height:
                # 原实现直接 .group(1)：样式缺失时抛出难以定位的 AttributeError
                raise RuntimeError(f"无法从验证码元素样式解析尺寸: {style!r}")
            bg_width = float(m_width.group(1))
            bg_height = float(m_height.group(1))

            # 直接用内存字节解码，避免并发下共享文件被覆盖/删除
            captcha = ICR.load_image(bg_bytes)
            if captcha is None:
                raise RuntimeError("验证码图片解析失败（内容损坏）")
            raw_w, raw_h = captcha.shape[1], captcha.shape[0]

            final_x = int(x / raw_w * bg_width - bg_width / 2)
            final_y = int(y / raw_h * bg_height - bg_height / 2)

            from selenium.webdriver import ActionChains
            ActionChains(driver).move_to_element_with_offset(slideBg, final_x, final_y).click().perform()

        confirm = wait.until(EC.element_to_be_clickable((By.XPATH, '//*[@id="tcStatus"]/div[2]/div[2]/div/div')))
        logger.info("提交验证码")
        confirm.click()
        time.sleep(5)
        result = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="tcOperation"]')))
        # class 改为包含判断：精确相等在 class 顺序或新增类名时会误判失败
        if 'show-success' in (result.get_attribute("class") or ""):
            logger.info("验证码通过")
            return
        else:
            logger.error("验证码未通过，正在重试")
    else:
        logger.error("验证码识别失败，正在重试")

    if attempt >= max_attempts:
        # 原实现无条件递归且无上限：验证码持续失败会递归到 RecursionError
        # 或撞上工作流超时上限。改为有限次数后向上抛出，由账号级重试兜底
        raise RuntimeError(f"验证码连续 {attempt} 次尝试未通过，放弃本次处理")

    reload = driver.find_element(By.XPATH, '//*[@id="reload"]')
    time.sleep(5)
    reload.click()
    time.sleep(5)
    process_captcha(driver, wait, attempt + 1, max_attempts)

def download_captcha_img(driver, wait):
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.wait import WebDriverWait

    # 并发安全：原实现把验证码图片写入共享的固定路径 temp/captcha.jpg、temp/sprite.jpg，
    # 且每次先清空 temp 下所有文件。多账号并发时互相覆盖/删除，导致识别到错误图片或
    # 文件不存在。改为全程内存传递（bytes），不再落地共享路径。
    try:
        current_ua = driver.execute_script("return navigator.userAgent;")
    except Exception:
        current_ua = None

    slideBg = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="slideBg"]')))
    img1_style = slideBg.get_attribute("style")
    img1_url = get_url_from_style(img1_style)
    logger.info("开始下载验证码图片(1): " + img1_url)
    bg_bytes = download_image_bytes(img1_url, user_agent=current_ua)

    sprite = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="instruction"]/div/img')))
    img2_url = sprite.get_attribute("src")
    logger.info("开始下载验证码图片(2): " + img2_url)
    sprite_bytes = download_image_bytes(img2_url, user_agent=current_ua)

    return bg_bytes, sprite_bytes

def download_image_bytes(url, user_agent=None):
    """下载图片并返回 bytes；不写文件，避免并发账号共用文件名的竞争。"""
    import requests

    headers = {}
    if user_agent:
        headers['User-Agent'] = user_agent

    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code == 200:
            return response.content
        logger.error(f"下载图片失败！状态码: {response.status_code}")
        return None
    except Exception as e:
        logger.error(f"下载图片异常: {e}")
        return None

def read_points(driver):
    """读取当前积分；失败返回 None。

    积分属于展示信息，且其 XPath 为绝对路径（改版易失效），
    因此读取失败不应影响签到结论。
    """
    modules = import_selenium_modules()
    By = modules['By']
    try:
        raw = driver.find_element(
            By.XPATH,
            '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[1]/div[1]/div/p/div/h3'
        ).get_attribute("textContent")
        digits = ''.join(re.findall(r'\d+', raw or ''))
        return int(digits) if digits else None
    except Exception as points_error:
        logger.debug(f"读取积分失败: {type(points_error).__name__}")
        return None

def get_url_from_style(style):
    import re
    # 与验证码样式解析同理：re.search 返回 None 时直接 .group(1) 会抛误导性 AttributeError
    match = re.search(r'url\(["\']?(.*?)["\']?\)', style or "")
    if not match:
        raise RuntimeError(f"无法从样式解析图片地址: {style!r}")
    return match.group(1)

def run_checkin(account_user=None, account_pwd=None):
    modules = import_selenium_modules()
    webdriver = modules['webdriver']
    ActionChains = modules['ActionChains']
    By = modules['By']
    EC = modules['EC']
    WebDriverWait = modules['WebDriverWait']
    TimeoutException = modules['TimeoutException']
    
    current_user = account_user or user
    current_pwd = account_pwd or pwd
    driver = None
    retry_stats = {'count': 0}

    masked_user = mask_username(current_user)
    
    class PrefixAdapter(logging.LoggerAdapter):
        def process(self, msg, kwargs):
            return '[%s] %s' % (self.extra['prefix'], msg), kwargs

    logger_adapter = PrefixAdapter(logger, {'prefix': masked_user})
    
    try:
        logger_adapter.info(f"开始执行签到任务...")
        
        logger_adapter.info("初始化 Selenium（账号专属配置）")
        driver = init_selenium(current_user)
        
        # 按脚本所在目录定位，避免工作目录不同导致 FileNotFoundError
        stealth_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stealth.min.js")
        with open(stealth_path, mode="r") as f:
            js = f.read()
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": js})
        
        fingerprint_js = generate_fingerprint_script(current_user)
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": fingerprint_js})
        logger_adapter.info("已注入浏览器指纹脚本（账号专属指纹）")
        
        wait = WebDriverWait(driver, timeout)
        
        load_cookies(driver, current_user)
        logger_adapter.info("正在跳转积分页...")
        driver.get("https://app.rainyun.com/account/reward/earn")
        time.sleep(3)
        
        if "/auth/login" in driver.current_url:
            logger_adapter.info("Cookie 已失效，使用账号密码登录")
            
            try:
                username = wait.until(EC.visibility_of_element_located((By.NAME, 'login-field')))
                password = wait.until(EC.visibility_of_element_located((By.NAME, 'login-password')))
            except TimeoutException:
                logger_adapter.error("登录表单加载超时")
                return {
                    'status': False, 'msg': '登录表单加载超时', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count']
                }

            login_button = find_login_button(driver)
            if login_button is None:
                logger_adapter.error("未定位到登录按钮")
                dump_page_hints(driver)
                return {
                    'status': False, 'msg': '未找到登录按钮（页面结构可能已更新）', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count']
                }

            username.send_keys(current_user)
            password.send_keys(current_pwd)
            login_button.click()
            
            try:
                login_captcha = wait.until(EC.visibility_of_element_located((By.ID, 'tcaptcha_iframe_dy')))
                logger_adapter.warning("触发验证码！")
                driver.switch_to.frame("tcaptcha_iframe_dy")
                process_captcha(driver, wait)
            except TimeoutException:
                logger_adapter.info("未触发验证码")
            
            time.sleep(5)
            driver.switch_to.default_content()
            dismiss_modal_confirm(driver, timeout)
            
            current_url = driver.current_url or ""
            # 除 URL 外额外确认登录表单已消失：若登录失败页既不含 /auth/ 又含 /account，
            # 仅靠 URL 会误判为登录成功
            login_form_present = bool(driver.find_elements(By.NAME, 'login-field'))
            if (not login_form_present and "/auth/" not in current_url
                    and ("/dashboard" in current_url or "/account" in current_url)):
                logger_adapter.info("登录成功！")
                save_cookies(driver, current_user)
                driver.get("https://app.rainyun.com/account/reward/earn")
                time.sleep(2)
            else:
                logger_adapter.error(
                    f"登录失败，当前页面: {current_url} | 登录表单仍在: {login_form_present}")
                return {
                    'status': False, 'msg': '登录失败', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count']
                }
        else:
            logger_adapter.info("Cookie 有效，免密登录成功！")
        
        if "/account/reward/earn" not in driver.current_url:
            driver.get("https://app.rainyun.com/account/reward/earn")

        driver.implicitly_wait(5)
        time.sleep(1)
        dismiss_modal_confirm(driver, timeout)
        dismiss_modal_confirm(driver, timeout)
        
        earn = find_earn_element(driver)
        if earn is None:
            logger_adapter.error(f"未定位到签到按钮，当前 URL: {driver.current_url}")
            dump_page_hints(driver)
            return {
                'status': False, 'msg': '未找到签到按钮（页面结构可能已更新）', 'points': 0,
                'username': masked_user,
                'retries': retry_stats['count']
            }
        btn_text = (earn.text or "").strip()
        kind = classify_checkin_button(btn_text)
        logger_adapter.info(f"签到按钮文字: [{btn_text}] -> 判定: {kind}")

        # 无法判断状态时不得当作已签到成功（原实现会把空文本/未知文案一律判为已签到）
        if kind in ("empty", "unknown"):
            logger_adapter.error(f"签到按钮文案无法识别（{kind}），不判定为成功")
            dump_page_hints(driver)
            return {
                'status': False,
                'msg': '签到按钮文本为空' if kind == "empty" else '签到按钮文案无法识别',
                'points': 0,
                'username': masked_user,
                'retries': retry_stats['count']
            }

        if kind == "done":
            logger_adapter.info(f"今日已签到（按钮显示: {btn_text}）")
        else:
            points_before = read_points(driver)
            logger_adapter.info("点击领取奖励")
            earn.click()
            state = wait_captcha_or_modal(driver, timeout)
            if state == "captcha":
                logger_adapter.info("处理验证码")
                try:
                    captcha_iframe = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, "iframe[id^='tcaptcha_iframe']")))
                    driver.switch_to.frame(captcha_iframe)
                    process_captcha(driver, wait)
                finally:
                    driver.switch_to.default_content()
                driver.implicitly_wait(5)
            else:
                logger_adapter.info("未触发验证码")

            # 点击后必须确认签到真的生效（按钮文案变为已完成，或积分增加）。
            # 原实现点击后无论是否生效都返回成功，会掩盖按钮被遮挡、点击无效等问题。
            verified = False
            verify_reason = ""
            for _ in range(3):
                time.sleep(2)
                try:
                    earn_after = find_earn_element(driver)
                    text_after = (earn_after.text or "").strip() if earn_after else ""
                    if classify_checkin_button(text_after) == "done":
                        verified = True
                        verify_reason = f"按钮文案变为 [{text_after}]"
                        break
                    points_after = read_points(driver)
                    if (points_before is not None and points_after is not None
                            and points_after > points_before):
                        verified = True
                        verify_reason = f"积分 {points_before} -> {points_after}"
                        break
                    verify_reason = f"按钮文案 [{text_after}]，积分 {points_before} -> {points_after}"
                except Exception as verify_error:
                    verify_reason = f"校验异常: {type(verify_error).__name__}"

            if not verified:
                # 无法确认存在两种可能：① 今日已签到过（雨云按钮文案不随领取状态变化，
                # 始终显示「领取奖励」，再次点击积分也不会增加）；② 点击确实无效。
                # 二者无法区分。若判为失败，会导致每天第二次及以后的所有运行全部报失败，
                # 因此保守按「已执行点击」处理并记录警告，日志保留以便排查。
                logger_adapter.warning(
                    f"点击后未能确认签到生效（{verify_reason}），可能今日已签到过；按已点击处理")
            else:
                logger_adapter.info(f"签到已确认生效（{verify_reason}）")

        # 积分为展示信息且 XPath 为绝对路径，读取失败不影响签到结论
        current_points = read_points(driver)
        if current_points is None:
            current_points = 0
            logger_adapter.warning("读取积分失败（不影响签到结论）")
        else:
            logger_adapter.info(f"当前剩余积分: {current_points} | 约为 {current_points / 2000:.2f} 元")
        logger_adapter.info("签到任务执行成功！")
        return {
            'status': True,
            'msg': '签到成功',
            'points': current_points,
            'username': masked_user,
            'retries': retry_stats['count']
        }
            
    except Exception as e:
        logger_adapter.error(f"签到任务执行失败: {e}")
        import traceback
        logger_adapter.error(f"详细错误信息: {traceback.format_exc()}")
        return {
            'status': False,
            'msg': f'执行异常: {str(e)[:50]}...',
            'points': 0,
            'username': masked_user,
            'retries': retry_stats['count']
        }
    finally:
        if driver is not None:
            try:
                logger_adapter.info("正在关闭 WebDriver...")
                try:
                    driver.quit()
                    logger_adapter.info("WebDriver 已安全关闭")
                except Exception as e:
                    logger_adapter.error(f"关闭 WebDriver 时出错: {e}")
                
                time.sleep(1)
                
                try:
                    if hasattr(driver, 'service') and driver.service.process:
                        process = driver.service.process
                        pid = process.pid
                        
                        if os.name == 'posix' and pid:
                            try:
                                subprocess.run(['pkill', '-9', '-P', str(pid)], stderr=subprocess.DEVNULL)
                            except Exception:
                                pass

                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                            logger_adapter.info(f"已终止 ChromeDriver 进程 (PID: {pid})")
                except Exception as e:
                    logger_adapter.debug(f"清理 ChromeDriver 进程时出错: {e}")
                        
            except Exception as e:
                logger_adapter.error(f"WebDriver 清理过程出现异常: {e}")

        # 注意：此处不再调用 unload_selenium_modules()。
        # 并发账号共用全局 selenium 模块，任一账号结束时卸载会导致
        # 其余线程重新导入模块（By/EC 类对象身份变化），存在竞态。
        # 统一改由 run_all_accounts() 在全部账号结束后调用一次。

def parse_accounts():
    usernames_raw = os.getenv("RAINYUN_USER", "").replace("\r\n", "\n").replace("\r", "\n")
    passwords_raw = os.getenv("RAINYUN_PASS", "").replace("\r\n", "\n").replace("\r", "\n")
    
    usernames = [u for u in usernames_raw.split("\n") if u.strip()]
    passwords = [p for p in passwords_raw.split("\n") if p.strip()]
    
    if len(usernames) != len(passwords):
        logger.warning(
            f"用户名({len(usernames)})与密码({len(passwords)})数量不匹配，仅使用前 "
            f"{min(len(usernames), len(passwords))} 组，请检查配置避免账号漏签"
        )
        min_len = min(len(usernames), len(passwords))
        usernames = usernames[:min_len]
        passwords = passwords[:min_len]

    accounts = [(u.strip(), p.strip()) for u, p in zip(usernames, passwords) if u.strip() and p.strip()]

    if not accounts:
        # 原实现会回退到假凭据 username/password 尝试登录，掩盖"未配置账号"的真实原因；
        # 改为显式失败，由 __main__ 以非零退出并触发工作流兜底通知
        raise ValueError(
            "未检测到有效账号：请检查 RAINYUN_USER / RAINYUN_PASS 配置"
            "（不能为空，且用户名与密码需一一对应）"
        )
    
    logger.info(f"检测到 {len(accounts)} 个账号")
    for i, (username, _) in enumerate(accounts, 1):
        masked_user = mask_username(username)
        logger.info(f"账号 {i}: {masked_user}")
    
    return accounts

def run_all_accounts():
    global notification_failed
    import concurrent.futures

    # 兼容读取：优先工作流配置的 MAX_RETRIES，其次旧名 CHECKIN_MAX_RETRIES，默认 2
    # min_value=0：负数会让 while 条件首次即失败，导致一个账号都不签
    max_retries = _safe_int_value(
        os.getenv("MAX_RETRIES") or os.getenv("CHECKIN_MAX_RETRIES"), 2, "MAX_RETRIES", min_value=0)
    # min_value=1：ThreadPoolExecutor 拒绝非正数
    max_workers = _safe_int_env("MAX_WORKERS", 3, min_value=1)
    # 账号启动间隔上限（秒）：错峰启动降低同源风控概率，行为与原实现一致
    stagger_delay = _safe_int_env("MAX_DELAY", 15, min_value=0)

    accounts = parse_accounts()
    # 以 index 作为结果键：用户名重复时后写会覆盖前写，导致账号丢失与统计失真
    results = {}

    for i, (username, password) in enumerate(accounts):
        results[i] = {
            'username': username,
            'password': password,
            'result': None,
            'retry_count': 0,
            'index': i + 1
        }

    pending_indexes = list(range(len(accounts)))
    current_attempt = 0

    while pending_indexes and current_attempt <= max_retries:
        if current_attempt == 0:
            logger.info(f"========== 开始执行签到任务（共 {len(pending_indexes)} 个账号，并发数: {max_workers}） ==========")
        else:
            logger.info(f"========== 第 {current_attempt} 次重试（共 {len(pending_indexes)} 个失败账号） ==========")

        failed_indexes = []
        future_to_index = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            for order, idx in enumerate(pending_indexes):
                if order > 0 and stagger_delay > 0:
                     lower_bound = 5
                     upper_bound = max(5, stagger_delay)
                     actual_delay = random.randint(lower_bound, upper_bound)
                     logger.info(f"随机等待 {actual_delay} 秒后启动下一个账号任务...")
                     time.sleep(actual_delay)

                entry = results[idx]
                account_idx = entry['index']
                retry_info = f"（第 {entry['retry_count'] + 1} 次尝试）" if entry['retry_count'] > 0 else ""
                logger.info(f"========== 启动账号 {account_idx}/{len(accounts)} {retry_info} ==========")

                future = executor.submit(run_checkin, entry['username'], entry['password'])
                future_to_index[future] = idx

            for future in concurrent.futures.as_completed(future_to_index):
                idx = future_to_index[future]
                entry = results[idx]
                account_idx = entry['index']

                try:
                    result = future.result()
                    entry['result'] = result

                    if result['status']:
                        logger.info(f"✅ 账号 {account_idx} 签到成功")
                    else:
                        logger.error(f"❌ 账号 {account_idx} 签到失败: {result['msg']}")
                        entry['retry_count'] += 1
                        if entry['retry_count'] <= max_retries:
                            failed_indexes.append(idx)
                except Exception as e:
                    logger.error(f"❌ 账号 {account_idx} 执行异常: {e}")
                    entry['retry_count'] += 1
                    if entry['retry_count'] <= max_retries:
                        failed_indexes.append(idx)

        pending_indexes = failed_indexes
        current_attempt += 1

        if pending_indexes:
            retry_wait = _safe_int_env("CHECKIN_RETRY_WAIT", 60, min_value=0)
            logger.info(f"等待 {retry_wait} 秒后开始重试 {len(pending_indexes)} 个失败账号...")
            time.sleep(retry_wait)

    final_results = [results[i]['result'] for i in range(len(accounts))]
    success_count = len([r for r in final_results if r and r['status']])

    retry_entries = [(results[i]['username'], results[i]['retry_count'], results[i]['result'])
                     for i in range(len(accounts)) if results[i]['retry_count'] > 0]
    if retry_entries:
        logger.info(f"重试统计: {len(retry_entries)} 个账号进行了重试")
        for username, count, res in retry_entries:
            masked_user = mask_username(username)
            final_status = "成功" if res and res['status'] else "失败"
            logger.info(f"  - {masked_user}: 重试 {count} 次, 最终{final_status}")

    failed_count = len(accounts) - success_count
    notify_only_failure = os.getenv("NOTIFY_ONLY_FAILURE", "false").lower() == "true"
    
    if accounts:
        notify_enabled = os.getenv("NOTIFY_ENABLED", "true").strip().lower() != "false"
        if not notify_enabled:
            logger.info("已按输入关闭通知（NOTIFY_ENABLED=false）")
        elif notify_only_failure and failed_count == 0:
            logger.info("所有账号签到成功，跳过推送通知（NOTIFY_ONLY_FAILURE=true）")
        else:
            try:
                import notify
                logger.info("正在发送通知...")
                
                # 通知需自带运行标识，避免多轮运行（尤其手动调试）时无法区分是哪一次
                total_count = len(accounts)
                if failed_count == 0:
                    status_mark = "✅"
                elif success_count == 0:
                    status_mark = "❌"
                else:
                    status_mark = "⚠️"

                trigger_event = os.getenv("TRIGGER_EVENT", "").strip()
                trigger_desc = {
                    "schedule": "定时任务",
                    "workflow_dispatch": "手动触发",
                }.get(trigger_event, trigger_event or "未知")

                if os.getenv("GITHUB_RUN_URL", "").strip():
                    beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
                else:
                    beijing_now = datetime.now()

                notification_title = f"{status_mark} 雨云签到 {success_count}/{total_count} 成功"
                notification_content = (
                    f"运行时间: {beijing_now.strftime('%Y-%m-%d %H:%M')}\n"
                    f"触发方式: {trigger_desc}\n"
                    f"总账户数: {total_count} | 成功: {success_count} | 失败: {failed_count}\n"
                )
                if os.getenv("GITHUB_RUN_URL", "").strip():
                    notification_content += f"运行日志: {os.getenv('GITHUB_RUN_URL').strip()}\n"
                notification_content += "\n详细结果：\n"
                
                for i, result in enumerate(final_results, 1):
                    if result:
                        if result['status']:
                            notification_content += f"\n{i}. {result['username']}: ✅ 成功 - 积分 {result['points']}"
                        else:
                            notification_content += f"\n{i}. {result['username']}: ❌ 失败 - {result['msg']}"
                
                send_result = notify.send(notification_title, notification_content)
                # 三态语义：ok=已送达；skipped=运维按 SKIP_PUSH_TITLE 主动跳过（不算失败，
                # 也不应触发兜底）；failed=所有渠道投递失败
                if send_result in ("ok", "skipped"):
                    # 仅在已送达或主动跳过时写标记：工作流据此判断无需再补发，
                    # 避免「结果已知但用户收不到任何提示」
                    try:
                        with open(".notify_sent", "w", encoding="utf-8") as marker:
                            marker.write(notification_title)
                    except Exception as marker_error:
                        logger.warning(f"写入通知标记失败: {marker_error}")
                    if send_result == "skipped":
                        logger.info("通知已按 SKIP_PUSH_TITLE 主动跳过")
                else:
                    logger.error("所有通知渠道均推送失败，将以失败状态结束以便兜底通知")
                    notification_failed = True
            except Exception as e:
                logger.warning(f"发送通知失败: {e}")
                notification_failed = True
    
    logger.info("任务完成，执行最终清理...")
    cleanup_zombie_processes()
    # 全部账号结束后再统一卸载 selenium 模块（并发运行期间卸载会影响其他线程）
    try:
        unload_selenium_modules()
    except Exception as unload_error:
        logger.debug(f"卸载 selenium 模块失败（不影响结果）: {unload_error}")

    return success_count > 0


if __name__ == "__main__":
    # 配置（timeout/debug/linux/user/pwd）与 logger 已在模块级初始化，此处不再重复定义
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

    ver = "2.6 (ICR + Cookie)"
    logger.info("------------------------------------------------------------------")
    logger.info(f"雨云自动签到工作流 v{ver}")
    logger.info("------------------------------------------------------------------")

    setup_sigchld_handler()
    cleanup_zombie_processes()

    try:
        all_succeeded = run_all_accounts()
    except Exception as run_error:
        # 配置缺失等启动期错误：以非零退出，由工作流兜底通知告知用户
        logger.error(f"签到任务执行失败: {run_error}")
        sys.exit(1)

    # 全部账号失败时以非零退出码结束，使工作流标记为失败，
    # 避免「签到失败但运行显示成功」导致长期无人察觉
    if not all_succeeded:
        logger.error("所有账号签到均失败，以失败状态退出")
        sys.exit(1)

    # 签到成功但通知发送失败：同样以非零退出，让工作流兜底通知补发，
    # 避免「结果已知但用户收不到任何提示」
    if notification_failed:
        logger.error("通知发送失败，以失败状态退出以便触发兜底通知")
        sys.exit(2)
