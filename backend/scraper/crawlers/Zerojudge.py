import datetime
import logging
import os
import pickle
import urllib.parse
from pathlib import Path
from time import monotonic, sleep

import requests
from scraper.chrome_profile import (
    ChromeProfileNotReadyError,
    click_first_google_account,
    create_chrome_driver,
    get_chrome_profile,
    needs_manual_google_interaction,
    open_profile_browser,
)
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By

from .base import OnlineJudgeFetcher, Submission


class ZerojudgeFetcher(OnlineJudgeFetcher):

    COOKIE_PATH = "data/zj_cookies.pkl"
    _AUTH_PENDING_PATHS = (
        "/login",
        "/insertgoogleuser",
        "/callbackinsertgoogleuser",
        "/googlelogin",
        "/callbackgooglelogin",
    )

    _cached_session: requests.Session | None = None

    def _get_authenticated_session(self, force_login: bool = False) -> requests.Session:
        """
        取得已認證的 requests.Session。策略：
        1. 回傳已快取的 instance session（若有且未要求強制重新登入）
        2. 嘗試從磁碟載入已儲存的 cookie 並驗證是否仍有效
        3. 都失敗才透過 Chrome Profile（或帳密 fallback）重新登入
        """
        # 1. 使用已快取的 session
        if not force_login and self._cached_session is not None:
            return self._cached_session

        # 2. 嘗試從磁碟載入已儲存的 cookie
        if not force_login:
            session = self._try_load_saved_cookies()
            if session is not None:
                self._cached_session = session
                return session

        # 3. 執行完整的瀏覽器登入
        session = self._selenium_login()
        self._cached_session = session
        return session

    @staticmethod
    def _build_session(cookies: list[dict]) -> requests.Session:
        session = requests.Session()
        for cookie in cookies:
            session.cookies.set(cookie["name"], cookie["value"])
        return session

    def _verify_session(self, session: requests.Session) -> bool:
        """用輕量 API 請求驗證 Zerojudge session 是否有效。"""
        encoded_account = urllib.parse.quote(self.config["Username"])
        test_url = f"https://zerojudge.tw/Submissions.api?account={encoded_account}&page=1"
        res = session.get(test_url)
        if res.status_code != 200:
            return False
        try:
            data = res.json()
            return data.get("data", {}).get("solutions") is not None
        except Exception:
            return False

    def _save_cookies(self, cookies: list[dict]) -> None:
        cookie_dir = os.path.dirname(self.COOKIE_PATH)
        if cookie_dir:
            os.makedirs(cookie_dir, exist_ok=True)
        with open(self.COOKIE_PATH, "wb") as f:
            pickle.dump(cookies, f)

    def _try_load_saved_cookies(self) -> requests.Session | None:
        """嘗試從磁碟載入已儲存的 cookie，並驗證是否仍有效。"""
        if not os.path.exists(self.COOKIE_PATH):
            return None

        try:
            with open(self.COOKIE_PATH, "rb") as f:
                cookies = pickle.load(f)
            session = self._build_session(cookies)
            if self._verify_session(session):
                logging.info("Zerojudge: 使用已儲存的 cookie 驗證成功。")
                return session

            logging.info("Zerojudge: 已儲存的 cookie 已過期，需要重新登入。")
            return None

        except Exception as e:
            logging.warning(f"Zerojudge: 載入已儲存的 cookie 時發生錯誤: {e}")
            return None

    def _selenium_login(self) -> requests.Session:
        """
        優先透過已登入的 Chrome Profile 進行 Google 登入；
        若 Profile 尚未初始化且設定檔留有 Password，則退回既有帳密登入。
        """
        try:
            profile_dir = get_chrome_profile(auto_setup=False)
        except ChromeProfileNotReadyError:
            if self.config.get("Password"):
                logging.info("Zerojudge: Chrome Profile 尚未初始化，退回帳密登入。")
                return self._password_login()
            logging.info("Zerojudge: Chrome Profile 尚未初始化且未設定 Password，啟動引導登入。")
            profile_dir = get_chrome_profile(auto_setup=True)

        return self._google_profile_login(profile_dir)

    @classmethod
    def _is_zerojudge_authenticated_url(cls, url: str) -> bool:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()
        path = parsed.path.lower()
        if not (host == "zerojudge.tw" or host.endswith(".zerojudge.tw")):
            return False
        return not any(path.startswith(prefix) for prefix in cls._AUTH_PENDING_PATHS)

    def _trigger_zerojudge_google_login(self, browser) -> None:
        """從 Zerojudge 登入頁點擊「用 Google 登入」，失敗時直接導向 /InsertGoogleUser。"""
        try:
            google_btn = browser.find_element(
                By.XPATH, '//div[@id="login-app"]//a[contains(@href, "InsertGoogleUser")]'
            )
            google_btn.click()
            return
        except Exception:
            pass
        browser.get("https://zerojudge.tw/InsertGoogleUser")

    def _attempt_google_login(
        self,
        browser,
        *,
        headless: bool,
        timeout: int,
    ) -> requests.Session | None:
        """在已掛載 Chrome Profile 的瀏覽器中嘗試完成 Zerojudge Google 登入並回傳驗證後的 Session。"""
        browser.get("https://zerojudge.tw/UserStatistic")
        sleep(2)

        # 1. 若 Profile 內 Zerojudge 本身仍為登入狀態，直接擷取 Cookie 驗證
        if self._is_zerojudge_authenticated_url(browser.current_url):
            cookies = browser.get_cookies()
            session = self._build_session(cookies)
            if self._verify_session(session):
                self._save_cookies(cookies)
                return session

        # 2. 觸發 Google OAuth 登入
        self._trigger_zerojudge_google_login(browser)

        # 3. 輪詢等待 Google OAuth 跳轉回 Zerojudge
        deadline = monotonic() + timeout
        account_clicked = False

        while monotonic() < deadline:
            current_url = browser.current_url

            if self._is_zerojudge_authenticated_url(current_url):
                if "/userstatistic" not in current_url.lower():
                    browser.get("https://zerojudge.tw/UserStatistic")
                    sleep(2)
                if self._is_zerojudge_authenticated_url(browser.current_url):
                    cookies = browser.get_cookies()
                    session = self._build_session(cookies)
                    if self._verify_session(session):
                        self._save_cookies(cookies)
                        return session

            if "accounts.google.com" in current_url.lower():
                if headless and needs_manual_google_interaction(browser, current_url):
                    logging.info("Zerojudge: Headless 遇到需手動操作的 Google 驗證頁，立即切換為可見視窗。")
                    return None
                if not account_clicked and click_first_google_account(browser):
                    account_clicked = True
                    sleep(2)
                    continue

            sleep(1)

        return None

    def _google_profile_login(self, profile_dir: Path) -> requests.Session:
        """先以 Headless 靜默嘗試 Google 登入，失敗或逾時再改開可見視窗讓使用者手動完成。"""
        logging.info("Zerojudge: 嘗試以 Headless Chrome Profile 靜默登入...")
        try:
            with open_profile_browser(profile_dir, headless=True) as browser:
                session = self._attempt_google_login(browser, headless=True, timeout=20)
                if session is not None:
                    logging.info("Zerojudge: Headless Chrome Profile 自動登入成功。")
                    return session
        except Exception as e:
            logging.warning(f"Zerojudge: Headless Chrome Profile 登入失敗，將改開可見視窗重試: {e}")

        logging.info("Zerojudge: 開啟可見 Chrome 視窗進行 Google 登入...")
        print("=========================================================")
        print("Headless 靜默登入未完成，已改開可見瀏覽器視窗。")
        print("若遇到 Google 帳號選擇、授權或 2FA，請在視窗中手動完成。")
        print("程式將會等待您完成登入後自動繼續 (最多等待 2 分鐘)...")
        print("=========================================================")

        with open_profile_browser(profile_dir, headless=False) as browser:
            session = self._attempt_google_login(browser, headless=False, timeout=120)
            if session is not None:
                logging.info("Zerojudge: 可見視窗 Chrome Profile 登入成功。")
                return session

        error_msg = "透過 Chrome Profile 登入 Zerojudge 逾時 (超過 2 分鐘)"
        print(f"ERROR: {error_msg}")
        logging.error(error_msg)
        raise TimeoutError(error_msg)

    def _password_login(self) -> requests.Session:
        """舊版帳密登入流程（當 Chrome Profile 尚未初始化且有設定 Password 時作為 fallback）。"""
        chrome_options = Options()
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")

        browser = create_chrome_driver(webdriver.Chrome, options=chrome_options)
        try:
            browser.get("https://zerojudge.tw/Login")

            username = browser.find_element(By.XPATH, '//div[@id="login-app"]//input[@placeholder="請輸入帳號"]')
            password = browser.find_element(By.XPATH, '//div[@id="login-app"]//input[@type="password"]')
            username.send_keys(self.config["Username"])
            password.send_keys(self.config["Password"])
            login_button = browser.find_element(By.XPATH, '//div[@id="login-app"]//button[normalize-space()="登入"]')

            print("=========================================================")
            print("若遇到 Zerojudge 的 reCAPTCHA 驗證，請手動在彈出的瀏覽器中完成。")
            print("程式將會等待您完成驗證並登入後自動繼續 (最多等待 2 分鐘)...")
            print("=========================================================")

            sleep(1)
            login_button.click()

            timeout = 120
            elapsed = 0
            while "Login" in browser.current_url:
                sleep(2)
                elapsed += 2
                if elapsed >= timeout:
                    try:
                        error_message = browser.find_element(
                            By.XPATH, "/html/body/div[3]/div/div/div/div[2]/form/div[1]"
                        ).text
                    except Exception:
                        error_message = "無法登入且未取得錯誤訊息"

                    error_msg = f"登入 Zerojudge 逾時 (超過 2 分鐘)，最後狀態: {error_message}"
                    print(f"ERROR: {error_msg}")
                    logging.error(error_msg)
                    raise TimeoutError(error_msg)

            browser.get("https://zerojudge.tw/UserStatistic")
            sleep(3)

            cookies = browser.get_cookies()
            self._save_cookies(cookies)
            return self._build_session(cookies)
        finally:
            browser.quit()

    def fetch(self) -> list[Submission]:
        session = self._get_authenticated_session()

        encoded_account = urllib.parse.quote(self.config['Username'])
        page = 1
        url = f'https://zerojudge.tw/Submissions.api?account={encoded_account}&page={page}'

        raw_data = []
        lang_d = {"CPP":"C++", "PYTHON": "Python", "JAVA": "Java", "C": "C"}

        while True:

            lst = session.get(url)
            try:
                data = lst.json()
            except Exception as e:
                logging.error(f"Failed to parse JSON from Zerojudge API: {e}")
                break
                
            solutions = data.get("data", {}).get("solutions", [])
            if not solutions:
                break

            for item in solutions:
                title = f"{item['problemid']} - {item['problemTitle']}"
                dt = datetime.datetime.fromtimestamp(item["submittimeMs"] / 1000.0)
                date = dt.strftime('%Y-%m-%d %H:%M:%S')
                
                result = item.get("judgement", "")
                if result == "NA":
                    result = "WA"
                    
                lang = lang_d.get(item.get("language", ""), item.get("language", ""))

                raw_data.append(Submission(
                    題目名稱=title,
                    完成時間=date,
                    程式語言=lang,
                    結果=result,
                    網站="Zerojudge",
                    網址=f"https://zerojudge.tw/ShowProblem?problemid={item['problemid']}",
                    id=item['id'],
                ))

            page += 1
            url = f'https://zerojudge.tw/Submissions.api?account={encoded_account}&page={page}'

        return raw_data

    @property
    def supports_code_fetch(self) -> bool:
        return True

    def fetch_code(self, submission_id: int) -> str | None:
        """
        透過 Zerojudge 的 Solution.json API 抓取指定 submission 的程式碼。
        需要登入後的 session 才能存取。
        """
        try:
            session = self._get_authenticated_session()
            url = f"https://zerojudge.tw/Solution.json?data=Code&solutionid={submission_id}"
            res = session.get(url)

            if res.status_code != 200:
                logging.error(f"<Zerojudge> Failed to fetch code for submission {submission_id}: HTTP {res.status_code}")
                return None

            data = res.json()
            code = data.get("code")
            if code is None:
                logging.warning(f"<Zerojudge> No code found in response for submission {submission_id}")
                return None

            return code

        except Exception as e:
            logging.error(f"<Zerojudge> Error fetching code for submission {submission_id}: {e}")
            return None

