import argparse
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

from selenium.common.exceptions import NoSuchWindowException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.selenium_manager import SeleniumManager

DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent.parent / "data" / "chrome_profile"
PROFILE_READY_MARKER = ".profile_ready.json"
GOOGLE_LOGIN_URL = "https://accounts.google.com/"

_PROFILE_LOCK = threading.Lock()


class ChromeProfileNotReadyError(RuntimeError):
    """Raised when a logged-in Chrome profile is required but has not been initialized."""


def resolve_chrome_binary(uc_module=None) -> tuple[str | None, int | None]:
    """Find an installed Chrome binary or fall back to Selenium Manager's cached Chrome."""
    if uc_module is None:
        import undetected_chromedriver as uc_module

    browser_path = uc_module.find_chrome_executable()
    if not browser_path:
        browser_path = SeleniumManager().binary_paths(["--browser", "chrome"]).get("browser_path")

    version_main = None
    if browser_path and os.name != "nt":
        try:
            res = subprocess.run(
                [browser_path, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            match = re.search(r"(\d+)\.\d+\.\d+\.\d+", res.stdout)
            if match:
                version_main = int(match.group(1))
        except (OSError, subprocess.SubprocessError):
            pass

    return browser_path, version_main


def _has_profile_cookies(profile_dir: Path) -> bool:
    """Check whether Chrome has persisted a non-empty Cookies database in the profile."""
    candidates = (
        profile_dir / "Default" / "Cookies",
        profile_dir / "Default" / "Network" / "Cookies",
    )
    return any(p.is_file() and p.stat().st_size > 0 for p in candidates)


def is_chrome_profile_ready(profile_dir: Path | str = DEFAULT_PROFILE_DIR) -> bool:
    """Return True when the dedicated Chrome profile has been initialized and has saved cookies."""
    path = Path(profile_dir).expanduser().resolve()
    marker = path / PROFILE_READY_MARKER
    return marker.is_file() and _has_profile_cookies(path)


def _wait_for_profile_release(
    profile_dir: Path,
    pid: int | None = None,
    timeout: float = 5.0,
) -> None:
    """Wait until Chrome exits and releases its profile lock files (including dangling symlinks)."""
    deadline = monotonic() + timeout
    lock_names = ("SingletonLock", "lockfile")

    while monotonic() < deadline:
        if pid is not None and os.name != "nt":
            try:
                reaped_pid, _ = os.waitpid(pid, os.WNOHANG)
                if reaped_pid == pid:
                    pid = None
            except ChildProcessError:
                pass

            if pid is not None:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    pid = None
                except PermissionError:
                    pid = None
        elif os.name == "nt":
            pid = None

        lock_exists = any(os.path.lexists(profile_dir / name) for name in lock_names)
        if pid is None and not lock_exists:
            return
        sleep(0.1)

    if any(os.path.lexists(profile_dir / name) for name in lock_names):
        logging.warning(f"Chrome profile lock still present after {timeout}s: {profile_dir}")


def setup_chrome_profile(
    profile_dir: Path | str = DEFAULT_PROFILE_DIR,
    start_url: str = GOOGLE_LOGIN_URL,
) -> Path:
    """
    Launch clean native Chrome (without WebDriver automation flags) so the user can sign into
    their single Google account once, then persist the profile after the window is closed.
    """
    path = Path(profile_dir).expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)

    browser_path, _ = resolve_chrome_binary()
    if not browser_path:
        raise FileNotFoundError(
            "找不到可用的 Chrome 執行檔，請確認已安裝 Chrome 或可透過 Selenium Manager 取得。"
        )

    cmd = [
        browser_path,
        f"--user-data-dir={path}",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]

    print("=========================================================")
    print("即將開啟乾淨的原生 Chrome 視窗（無自動化標記）以建立爬蟲專用 Profile。")
    print(f"Profile 路徑：{path}")
    print("請在視窗中登入你的單一 Google 帳號（可順便開分頁登入 ZeroJudge）。")
    print("登入完成後，請直接關閉整個瀏覽器視窗以保存登入狀態。")
    print("=========================================================")

    with _PROFILE_LOCK:
        subprocess.run(cmd, check=False)
        _wait_for_profile_release(path)

    if not _has_profile_cookies(path):
        raise ChromeProfileNotReadyError(
            f"未在 {path} 偵測到 Chrome Cookie 資料，請確認已在瀏覽器中完成登入並正常關閉視窗。"
        )

    marker_data = {
        "initialized_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "profile_dir": str(path),
    }
    (path / PROFILE_READY_MARKER).write_text(
        json.dumps(marker_data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logging.info(f"Chrome profile initialized successfully at {path}")
    print(f"Chrome Profile 設定完成：{path}")
    return path


def get_chrome_profile(
    profile_dir: Path | str = DEFAULT_PROFILE_DIR,
    *,
    auto_setup: bool = False,
) -> Path:
    """
    Return the initialized Chrome profile directory.
    If not initialized yet, launch setup when auto_setup=True; otherwise raise ChromeProfileNotReadyError.
    """
    path = Path(profile_dir).expanduser().resolve()
    if is_chrome_profile_ready(path):
        return path

    if auto_setup:
        return setup_chrome_profile(path)

    raise ChromeProfileNotReadyError(
        f"Chrome Profile 尚未初始化：{path}。"
        "請先執行 `uv run python -m scraper.chrome_profile` 登入 Google，或以 auto_setup=True 呼叫。"
    )


def create_chrome_driver(factory, *args, **kwargs):
    """Initialize a Chrome WebDriver instance, preserving the original error on failure."""
    try:
        return factory(*args, **kwargs)
    except Exception as e:
        msg = f"Unable to start Chrome WebDriver: {type(e).__name__}: {e}"
        print(f"CRITICAL ERROR: {msg}")
        logging.critical(msg)
        if isinstance(e, WebDriverException):
            raise
        raise WebDriverException(msg) from e


def create_uc_chrome_driver(
    options=None,
    *,
    user_data_dir: Path | str | None = None,
    headless: bool = False,
    uc_module=None,
):
    """Launch undetected_chromedriver using system Chrome or Selenium Manager's cached Chrome."""
    if uc_module is None:
        import undetected_chromedriver as uc_module

    if options is None:
        options = uc_module.ChromeOptions()
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")

    try:
        browser_path, version_main = resolve_chrome_binary(uc_module)
        kwargs = {
            "options": options,
            "browser_executable_path": browser_path,
            "version_main": version_main,
            "headless": headless,
        }
        if user_data_dir is not None:
            kwargs["user_data_dir"] = str(Path(user_data_dir).expanduser().resolve())
        return uc_module.Chrome(**kwargs)
    except Exception as e:
        msg = f"Unable to start Chrome WebDriver: {type(e).__name__}: {e}"
        print(f"CRITICAL ERROR: {msg}")
        logging.critical(msg)
        if isinstance(e, WebDriverException):
            raise
        raise WebDriverException(msg) from e


@contextmanager
def open_profile_browser(
    profile_dir: Path | str = DEFAULT_PROFILE_DIR,
    *,
    headless: bool = False,
    auto_setup: bool = False,
) -> Iterator:
    """
    Context manager that opens undetected_chromedriver attached to the shared Chrome profile
    under a process-wide thread lock, ensuring clean shutdown and lock release on exit.
    """
    resolved_dir = get_chrome_profile(profile_dir, auto_setup=auto_setup)

    with _PROFILE_LOCK:
        import undetected_chromedriver as uc

        options = uc.ChromeOptions()
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")

        browser = create_uc_chrome_driver(
            options=options,
            user_data_dir=resolved_dir,
            headless=headless,
            uc_module=uc,
        )
        try:
            yield browser
        finally:
            pid = getattr(browser, "browser_pid", None)
            try:
                browser.quit()
            except Exception as e:
                logging.warning(f"Error closing Chrome profile browser: {e}")
            _wait_for_profile_release(resolved_dir, pid=pid)


def needs_manual_google_interaction(browser, current_url: str) -> bool:
    """Detect Google pages that require manual credentials or 2FA (so headless can abort early)."""
    lower_url = current_url.lower()
    manual_markers = (
        "/challenge/",
        "/signin/rejected",
        "/signin/v2/identifier",
        "/v3/signin/identifier",
    )
    if any(marker in lower_url for marker in manual_markers):
        return True

    for selector in ('input[type="password"]', 'input[type="email"]'):
        try:
            elements = browser.find_elements(By.CSS_SELECTOR, selector)
            if any(el.is_displayed() for el in elements):
                return True
        except Exception:
            continue
    return False


def click_first_google_account(browser) -> bool:
    """Click the first visible signed-in Google account on the OAuth account chooser."""
    for attr in ("data-identifier", "data-email"):
        try:
            elements = browser.find_elements(By.CSS_SELECTOR, f"[{attr}]")
            for el in elements:
                if el.get_attribute(attr) and el.is_displayed():
                    el.click()
                    return True
        except Exception:
            continue
    return False


def restore_main_window(browser, main_window: str) -> str:
    """Ensure focus returns to an open main window after an OAuth popup closes or finishes."""
    handles = browser.window_handles
    if main_window in handles:
        try:
            if browser.current_window_handle != main_window:
                browser.switch_to.window(main_window)
        except NoSuchWindowException:
            browser.switch_to.window(main_window)
        return main_window
    if handles:
        browser.switch_to.window(handles[0])
        return handles[0]
    return main_window


def switch_to_google_oauth_window(browser, main_window: str) -> str | None:
    """
    Find and focus a window currently on accounts.google.com (supports both popups and same-tab).
    Returns that window's URL if found; otherwise restores main_window and returns None.
    """
    handles = list(browser.window_handles)
    ordered = [h for h in handles if h != main_window] + ([main_window] if main_window in handles else [])

    for handle in ordered:
        try:
            browser.switch_to.window(handle)
            url = browser.current_url
            if "accounts.google.com" in url.lower():
                return url
        except NoSuchWindowException:
            continue

    restore_main_window(browser, main_window)
    return None


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="初始化或檢查爬蟲共用的 Chrome Profile（登入單一 Google 帳號）。"
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help=f"Chrome Profile 目錄路徑（預設：{DEFAULT_PROFILE_DIR}）",
    )
    parser.add_argument(
        "--url",
        default=GOOGLE_LOGIN_URL,
        help=f"初始化開啟的起始網址（預設：{GOOGLE_LOGIN_URL}）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="僅檢查 Profile 是否已初始化，不開啟瀏覽器。",
    )
    args = parser.parse_args(argv)

    if args.check:
        path = Path(args.profile_dir).expanduser().resolve()
        if is_chrome_profile_ready(path):
            print(f"Chrome Profile 已就緒：{path}")
            return 0
        print(f"Chrome Profile 尚未初始化：{path}")
        return 1

    try:
        setup_chrome_profile(profile_dir=args.profile_dir, start_url=args.url)
        return 0
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
