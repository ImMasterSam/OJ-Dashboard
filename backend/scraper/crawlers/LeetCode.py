import datetime
import logging
import os
import pickle
import urllib.parse
from pathlib import Path
from random import randint, uniform
from time import monotonic, sleep

import requests
from scraper.chrome_profile import (
    ChromeProfileNotReadyError,
    click_first_google_account,
    create_uc_chrome_driver,
    get_chrome_profile,
    needs_manual_google_interaction,
    open_profile_browser,
    restore_main_window,
    switch_to_google_oauth_window,
)
from selenium.webdriver.common.by import By

from .base import OnlineJudgeFetcher, Submission


class LeetCodeFetcher(OnlineJudgeFetcher):

    BASE_URL = "https://leetcode.com"
    COOKIE_PATH = "data/leetcode_cookies.pkl"
    _VALIDATION_QUERY = """
    query userProgressQuestionList($filters: UserProgressQuestionListInput) {
        userProgressQuestionList(filters: $filters) {
            totalNum
            questions {
                frontendId
                title
                titleSlug
            }
        }
    }
    """
    _HOMEPAGE_LOGIN_LOCATORS = (
        (By.ID, "navbar_sign_in_button"),
        (By.XPATH, '//a[normalize-space()="Log in" or normalize-space()="Sign in"]'),
        (By.XPATH, '//button[normalize-space()="Log in" or normalize-space()="Sign in"]'),
        (By.CSS_SELECTOR, 'a[href*="/accounts/login"]'),
        (
            By.XPATH,
            '//header//*[self::a or self::button][contains(normalize-space(), "Log in") or contains(normalize-space(), "Sign in")]',
        ),
    )
    _MODAL_GOOGLE_LOCATORS = (
        (By.CSS_SELECTOR, '[role="dialog"] a[href*="/accounts/google/login"]'),
        (
            By.CSS_SELECTOR,
            '[role="dialog"] button[aria-label*="Google" i], [role="dialog"] a[aria-label*="Google" i], '
            '[role="dialog"] button[title*="Google" i], [role="dialog"] a[title*="Google" i]',
        ),
        (
            By.XPATH,
            '//*[@role="dialog"]//*[self::a or self::button]'
            '[contains(@href, "google") '
            'or contains(translate(@aria-label, "GOOGLE", "google"), "google") '
            'or contains(translate(@title, "GOOGLE", "google"), "google") '
            'or contains(translate(@data-testid, "GOOGLE", "google"), "google") '
            'or contains(translate(., "GOOGLE", "google"), "google") '
            'or .//*[@data-icon="google"]]',
        ),
    )
    _PAGE_GOOGLE_LOCATORS = (
        (By.CSS_SELECTOR, 'a[href*="/accounts/google/login"]'),
        (By.CSS_SELECTOR, 'a[data-icon="google"], button[data-icon="google"], [data-icon="google"]'),
        (
            By.CSS_SELECTOR,
            'button[aria-label*="Google" i], a[aria-label*="Google" i], '
            'button[title*="Google" i], a[title*="Google" i]',
        ),
        (
            By.XPATH,
            '//*[self::a or self::button][contains(@href, "google") '
            'or contains(translate(@aria-label, "GOOGLE", "google"), "google") '
            'or contains(translate(@title, "GOOGLE", "google"), "google") '
            'or contains(translate(@data-testid, "GOOGLE", "google"), "google") '
            'or contains(translate(., "GOOGLE", "google"), "google")]',
        ),
    )

    _cached_session: requests.Session | None = None

    def _get_authenticated_session(self, force_login: bool = False) -> requests.Session:
        """
        取得已認證的 LeetCode requests.Session。策略：
        1. 回傳已快取的 instance session（若有且未要求強制重新登入）
        2. 嘗試從磁碟載入已儲存的 cookie 並透過 GraphQL 驗證
        3. 都失敗才透過 Chrome Profile（或手動密碼 fallback）重新登入
        """
        if not force_login and self._cached_session is not None:
            return self._cached_session

        if not force_login:
            session = self._try_load_saved_cookies()
            if session is not None:
                self._cached_session = session
                return session

        session = self._selenium_login()
        self._cached_session = session
        return session

    @classmethod
    def _build_session(cls, cookies: list[dict]) -> requests.Session:
        session = requests.Session()
        csrf_token = ""
        for cookie in cookies:
            session.cookies.set(cookie["name"], cookie["value"])
            if cookie["name"] == "csrftoken":
                csrf_token = cookie["value"]

        session.headers.update({
            "X-CSRFToken": csrf_token,
            "Content-Type": "application/json",
            "Referer": f"{cls.BASE_URL}/progress/",
        })
        return session

    @staticmethod
    def _has_auth_cookies(cookies: list[dict]) -> bool:
        cookie_map = {cookie.get("name"): cookie.get("value") for cookie in cookies}
        return bool(cookie_map.get("LEETCODE_SESSION") and cookie_map.get("csrftoken"))

    def _verify_session(self, session: requests.Session) -> bool:
        """發送極小花費的 GraphQL 請求驗證 LeetCode Cookie 是否仍有效。"""
        payload = {
            "query": self._VALIDATION_QUERY,
            "variables": {"filters": {"skip": 0, "limit": 1}},
            "operationName": "userProgressQuestionList",
        }
        try:
            res = session.post(f"{self.BASE_URL}/graphql/", json=payload)
            if res.status_code != 200:
                return False
            data = res.json()
            data_obj = data.get("data") or {}
            return "errors" not in data and data_obj.get("userProgressQuestionList") is not None
        except Exception:
            return False

    def _save_cookies(self, cookies: list[dict]) -> None:
        cookie_dir = os.path.dirname(self.COOKIE_PATH)
        if cookie_dir:
            os.makedirs(cookie_dir, exist_ok=True)
        with open(self.COOKIE_PATH, "wb") as f:
            pickle.dump(cookies, f)

    def _try_load_saved_cookies(self) -> requests.Session | None:
        """嘗試載入磁碟中已儲存的 LeetCode Cookie 並驗證有效性。"""
        if not os.path.exists(self.COOKIE_PATH):
            return None

        try:
            with open(self.COOKIE_PATH, "rb") as f:
                cookies = pickle.load(f)
            session = self._build_session(cookies)
            if self._verify_session(session):
                logging.info("LeetCode cookies validation passed.")
                return session

            logging.info("LeetCode: 已儲存的 cookie 已過期，需要重新登入。")
            return None
        except Exception as e:
            logging.error(f"Failed to load or validate LeetCode cookies: {e}")
            return None

    def _selenium_login(self) -> requests.Session:
        """
        優先透過已登入的 Chrome Profile 進行 Google 登入；
        若 Chrome Profile 尚未初始化，則退回原本無 Profile 的手動密碼登入。
        """
        try:
            profile_dir = get_chrome_profile(auto_setup=False)
        except ChromeProfileNotReadyError:
            logging.info("LeetCode: Chrome Profile 尚未初始化，退回無 Profile 的手動密碼登入。")
            return self._manual_password_login()

        return self._google_profile_login(profile_dir)

    @staticmethod
    def _is_leetcode_host(url: str) -> bool:
        host = urllib.parse.urlparse(url).netloc.lower()
        return host == "leetcode.com" or host.endswith(".leetcode.com")

    @classmethod
    def _is_leetcode_login_or_error_url(cls, url: str) -> bool:
        if not cls._is_leetcode_host(url):
            return False
        parsed = urllib.parse.urlparse(url)
        path = parsed.path.lower()
        return (
            path.startswith("/accounts/login")
            or path.startswith("/accounts/social/signup")
            or path.startswith("/accounts/social/login/error")
            or (path.startswith("/accounts/") and "error=" in parsed.query.lower())
        )

    @staticmethod
    def _is_cloudflare_interstitial(browser) -> bool:
        """偵測 Cloudflare 全頁防機器人驗證畫面。"""
        try:
            title = (browser.title or "").lower()
            if "just a moment" in title or "attention required" in title:
                return True
        except Exception:
            pass

        try:
            if "/cdn-cgi/challenge-platform" in (browser.current_url or "").lower():
                return True
        except Exception:
            pass

        for selector in ("#challenge-running", "#challenge-stage"):
            try:
                elements = browser.find_elements(By.CSS_SELECTOR, selector)
                if any(el.is_displayed() for el in elements):
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _has_cloudflare_turnstile(browser) -> bool:
        """偵測頁面內嵌的 Cloudflare Turnstile 驗證元件（供 Headless 模式提前中止）。"""
        for selector in (
            'iframe[src*="challenges.cloudflare.com"]',
            'input[name="cf-turnstile-response"]',
        ):
            try:
                elements = browser.find_elements(By.CSS_SELECTOR, selector)
                if any(el.is_displayed() for el in elements):
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _find_first_clickable(browser, locators: tuple[tuple[str, str], ...], timeout: float = 5.0):
        deadline = monotonic() + timeout
        while True:
            for by, selector in locators:
                try:
                    elements = browser.find_elements(by, selector)
                    for el in elements:
                        if el.is_displayed() and el.is_enabled():
                            return el
                except Exception:
                    continue
            if monotonic() >= deadline:
                return None
            sleep(0.3)

    @staticmethod
    def _click_element(browser, element) -> bool:
        try:
            element.click()
            return True
        except Exception:
            try:
                browser.execute_script("arguments[0].click();", element)
                return True
            except Exception:
                return False

    def _extract_verified_session(self, browser) -> requests.Session | None:
        """檢查目前瀏覽器 Cookie 是否含 LEETCODE_SESSION 並通過 GraphQL 驗證。"""
        try:
            cookies = browser.get_cookies()
        except Exception:
            return None

        if not self._has_auth_cookies(cookies):
            return None

        session = self._build_session(cookies)
        if self._verify_session(session):
            self._save_cookies(cookies)
            return session
        return None

    def _trigger_leetcode_google_login(self, browser) -> bool:
        """
        優先從 LeetCode 主頁右上角點擊 Log in，於彈出小框點擊 Google 圖示；
        若主頁找不到該彈窗按鈕，再嘗試 /accounts/login/ 頁面上的 Google 登入按鈕。
        """
        login_btn = self._find_first_clickable(browser, self._HOMEPAGE_LOGIN_LOCATORS, timeout=5.0)
        if login_btn is not None and self._click_element(browser, login_btn):
            sleep(1.5)
            modal_google_btn = self._find_first_clickable(
                browser,
                self._MODAL_GOOGLE_LOCATORS + self._PAGE_GOOGLE_LOCATORS,
                timeout=5.0,
            )
            if modal_google_btn is not None and self._click_element(browser, modal_google_btn):
                return True

        # 主頁彈窗未命中時，退而求其次嘗試 /accounts/login/ 上的 Google 按鈕
        try:
            current_url = (browser.current_url or "").lower()
        except Exception:
            current_url = ""

        if "/accounts/login" not in current_url:
            browser.get(f"{self.BASE_URL}/accounts/login/")
            sleep(2)

        page_google_btn = self._find_first_clickable(browser, self._PAGE_GOOGLE_LOCATORS, timeout=5.0)
        if page_google_btn is not None and self._click_element(browser, page_google_btn):
            return True

        return False

    def _prefill_leetcode_username(self, browser) -> None:
        """在 /accounts/login/ 頁面幫忙預填 Username（密碼留空由使用者手動輸入）。"""
        username_value = self.config.get("Username")
        if not username_value:
            return

        for by, selector in ((By.ID, "id_login"), (By.CSS_SELECTOR, 'input[name="login"]')):
            try:
                field = browser.find_element(by, selector)
                if field.is_displayed():
                    if not (field.get_attribute("value") or "").strip():
                        field.send_keys(username_value)
                    return
            except Exception:
                continue

    def _wait_for_manual_login_in_browser(
        self,
        browser,
        *,
        main_window: str | None = None,
        timeout: int = 120,
    ) -> requests.Session:
        """在既有的可見瀏覽器視窗導向 /accounts/login/，等待使用者手動完成密碼與 Cloudflare 驗證。"""
        if main_window is None:
            main_window = browser.current_window_handle
        main_window = restore_main_window(browser, main_window)

        if "/accounts/login" not in (browser.current_url or "").lower():
            browser.get(f"{self.BASE_URL}/accounts/login/")
            sleep(3)

        self._prefill_leetcode_username(browser)

        print("=========================================================")
        print("請手動在彈出的瀏覽器中輸入密碼並完成 Cloudflare 防機器人驗證。")
        print(f"程式將會在您登入完成後自動繼續 (最多等待 {timeout} 秒)...")
        print("=========================================================")

        deadline = monotonic() + timeout
        while monotonic() < deadline:
            handles = list(browser.window_handles)
            if len(handles) <= 1:
                main_window = restore_main_window(browser, main_window)
                current_url = browser.current_url
                if self._is_leetcode_host(current_url) and "/accounts/login" not in current_url.lower():
                    sleep(2)
                    session = self._extract_verified_session(browser)
                    if session is not None:
                        return session
            sleep(2)

        error_msg = f"手動登入 LeetCode 逾時 (超過 {timeout} 秒)"
        print(f"ERROR: {error_msg}")
        logging.error(error_msg)
        raise TimeoutError(error_msg)

    def _attempt_google_login(
        self,
        browser,
        *,
        headless: bool,
        timeout: int,
    ) -> requests.Session | None:
        """在掛載 Chrome Profile 的瀏覽器中嘗試完成 LeetCode Google 登入。"""
        deadline = monotonic() + timeout
        main_window = browser.current_window_handle

        browser.get(f"{self.BASE_URL}/")
        sleep(2)

        # 1. 處理主頁可能出現的 Cloudflare 驗證
        if headless:
            if self._is_cloudflare_interstitial(browser) or self._has_cloudflare_turnstile(browser):
                logging.info("LeetCode: Headless 遇到 Cloudflare 驗證，立即切換為可見視窗。")
                return None
        elif self._is_cloudflare_interstitial(browser):
            print("偵測到 Cloudflare 驗證，請在彈出的視窗中完成驗證...")
            while self._is_cloudflare_interstitial(browser) and monotonic() < deadline:
                sleep(1)
            if monotonic() >= deadline:
                return None

        # 2. 若 Profile 內 LeetCode 本身仍為登入狀態，直接擷取 Cookie 驗證
        session = self._extract_verified_session(browser)
        if session is not None:
            return session

        # 3. 嘗試從主頁右上角 Log in 彈窗點擊 Google 圖示（失敗則試 /accounts/login/）
        triggered = self._trigger_leetcode_google_login(browser)
        if not triggered:
            if headless:
                logging.info("LeetCode: Headless 未找到 Google 登入按鈕，將切換為可見視窗。")
                return None
            logging.info("LeetCode: 未找到 Google 登入按鈕，改於同視窗進行手動密碼登入。")
            remaining = max(30, int(deadline - monotonic()))
            return self._wait_for_manual_login_in_browser(
                browser,
                main_window=main_window,
                timeout=remaining,
            )

        # 4. 輪詢等待 Google OAuth（原分頁或 Popup）完成並取得驗證後的 Cookie
        account_clicked = False
        saw_google_oauth = False

        while monotonic() < deadline:
            google_url = switch_to_google_oauth_window(browser, main_window)
            if google_url is not None:
                saw_google_oauth = True
                if headless and needs_manual_google_interaction(browser, google_url):
                    logging.info("LeetCode: Headless 遇到需手動操作的 Google 驗證頁，立即切換為可見視窗。")
                    return None
                if not account_clicked and click_first_google_account(browser):
                    account_clicked = True
                    sleep(2)
                    continue
                sleep(1)
                continue

            main_window = restore_main_window(browser, main_window)
            current_url = browser.current_url

            if headless and (
                self._is_cloudflare_interstitial(browser)
                or self._has_cloudflare_turnstile(browser)
            ):
                logging.info("LeetCode: Headless 遇到 Cloudflare 驗證，立即切換為可見視窗。")
                return None

            if self._is_leetcode_host(current_url):
                session = self._extract_verified_session(browser)
                if session is not None:
                    return session

                if saw_google_oauth and self._is_leetcode_login_or_error_url(current_url):
                    if headless:
                        logging.info("LeetCode: Headless Google 登入返回登入頁，切換為可見視窗。")
                        return None
                    logging.info("LeetCode: Google 登入未完成並返回登入頁，改於同視窗進行手動密碼登入。")
                    remaining = max(30, int(deadline - monotonic()))
                    return self._wait_for_manual_login_in_browser(
                        browser,
                        main_window=main_window,
                        timeout=remaining,
                    )

            sleep(1)

        return None

    def _google_profile_login(self, profile_dir: Path) -> requests.Session:
        """先以 Headless 靜默嘗試 Google 登入，失敗或遇驗證再改開可見視窗（必要時同視窗轉手動密碼登入）。"""
        logging.info("LeetCode: 嘗試以 Headless Chrome Profile 靜默登入...")
        try:
            with open_profile_browser(profile_dir, headless=True) as browser:
                session = self._attempt_google_login(browser, headless=True, timeout=20)
                if session is not None:
                    logging.info("LeetCode: Headless Chrome Profile 自動登入成功。")
                    return session
        except Exception as e:
            logging.warning(f"LeetCode: Headless Chrome Profile 登入失敗，將改開可見視窗重試: {e}")

        logging.info("LeetCode: 開啟可見 Chrome 視窗進行 Google 登入...")
        print("=========================================================")
        print("Headless 靜默登入未完成，已改開可見瀏覽器視窗。")
        print("若遇到 Cloudflare、Google 帳號選擇或 2FA，請在視窗中手動完成。")
        print("程式將會等待您完成登入後自動繼續 (最多等待 2 分鐘)...")
        print("=========================================================")

        with open_profile_browser(profile_dir, headless=False) as browser:
            session = self._attempt_google_login(browser, headless=False, timeout=120)
            if session is not None:
                logging.info("LeetCode: 可見視窗 Chrome Profile 登入成功。")
                return session

        error_msg = "透過 Chrome Profile 登入 LeetCode 逾時 (超過 2 分鐘)"
        print(f"ERROR: {error_msg}")
        logging.error(error_msg)
        raise TimeoutError(error_msg)

    def _manual_password_login(self) -> requests.Session:
        """無 Chrome Profile 時的原本手動密碼登入流程。"""
        logging.info("Cookies are invalid or missing. Launching manual login...")
        import undetected_chromedriver as uc

        chrome_options = uc.ChromeOptions()
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")

        browser = create_uc_chrome_driver(options=chrome_options, uc_module=uc)
        try:
            return self._wait_for_manual_login_in_browser(browser, timeout=120)
        finally:
            browser.quit()

    def fetch(self) -> list[Submission]:
        BASE_URL = 'https://leetcode.com'
        lang_d = {
            "cpp": "C++",
            "c": "C",
            "java": "Java",
            "python": "Python",
            "python3": "Python",
            "csharp": "C#",
            "javascript": "JavaScript",
            "typescript": "TypeScript",
            "php": "PHP",
            "swift": "Swift",
            "kotlin": "Kotlin",
            "dart": "Dart",
            "go": "Go",
            "ruby": "Ruby",
            "scala": "Scala",
            "rust": "Rust"
        }
        
        result_d = {
            "10": "AC",
            "11": "WA",
            "12": "MLE",
            "13": "RE",
            "14": "TLE",
            "15": "TLE",
            "20": "CE",
            "21": "Unknown Error",
            "Accepted": "AC",
            "Wrong Answer": "WA",
            "Time Limit Exceeded": "TLE",
            "Memory Limit Exceeded": "MLE",
            "Runtime Error": "RE",
            "Compile Error": "CE"
        }

        question_query = """
        query userProgressQuestionList($filters: UserProgressQuestionListInput) {
            userProgressQuestionList(filters: $filters) {
                totalNum
                questions {
                    translatedTitle
                    frontendId
                    title
                    titleSlug
                    difficulty
                    lastSubmittedAt
                    numSubmitted
                    questionStatus
                    lastResult
                    topicTags {
                        name
                        nameTranslated
                        slug
                    }
                }
            }
        }
        """

        submission_query = """
        query userProgressSubmissionList($offset: Int!, $limit: Int!, $questionSlug: String!) {
            userProgressSubmissionList(
                offset: $offset
                limit: $limit
                questionSlug: $questionSlug
            ) {
                submissions {
                    id
                    status
                    langName
                    timestamp
                }
                totalNum
            }
        }
        """

        loggin_session = self._get_authenticated_session()

        # 3. 正式抓取 GraphQL 資料
        raw_data = []

        # 抓取問題列表
        skip = 0
        limit = 50
        questions = []
        while True:
            payload = {
                "query": question_query,
                "variables": {
                    "filters": {
                        "skip": skip,
                        "limit": limit
                    }
                },
                "operationName": "userProgressQuestionList"
            }
            res = loggin_session.post(f"{BASE_URL}/graphql/", json=payload)
            if res.status_code == 429:
                logging.warning("LeetCode 429 Rate Limit hit. Waiting for 5 seconds...")
                sleep(5)
                continue
            if res.status_code != 200:
                logging.error(f"Failed to fetch questions: {res.status_code} {res.text}")
                break
                
            data = res.json()
            data_content = data.get("data") or {}
            user_progress = data_content.get("userProgressQuestionList") or {}
            q_list = user_progress.get("questions") or []
            
            if not q_list:
                if skip == 0:
                    logging.warning(f"No questions found or API error. Response: {data}")
                else:
                    logging.info("Finished fetching all questions.")
                break
                
            questions.extend(q_list)
            skip += limit
            sleep(randint(5, 10) / 10.0)

        logging.info(f"Total {len(questions)} questions fetched.")

        # 針對每題抓取 submissions
        for q in questions:
            slug = q.get("titleSlug")
            if not slug:
                continue
                
            sub_payload = {
                "query": submission_query,
                "variables": {
                    "offset": 0,
                    "limit": 20,
                    "questionSlug": slug
                }
            }
            
            while True:
                res = loggin_session.post(f"{BASE_URL}/graphql/", json=sub_payload)
                if res.status_code == 429:
                    logging.warning(f"LeetCode 429 Rate Limit hit on question {slug}. Waiting for 5 seconds...")
                    sleep(5)
                    continue
                if res.status_code != 200:
                    logging.error(f"Failed to fetch submissions for {slug}: {res.status_code}")
                    break
                    
                data = res.json()
                subs = data.get("data", {}).get("userProgressSubmissionList", {}).get("submissions", [])
                
                for sub in subs:
                    sub_time = datetime.datetime.fromtimestamp(int(sub["timestamp"])).strftime('%Y-%m-%d %H:%M:%S')
                    sub_lang = lang_d.get(str(sub.get("langName")), str(sub.get("langName")))
                    status_str = str(sub.get("status")).split(".")[0]
                    result = result_d.get(status_str, status_str)
                    
                    raw_data.append(Submission(
                        題目名稱=f"{q.get('frontendId')} - {q.get('title')}",
                        完成時間=sub_time,
                        程式語言=sub_lang,
                        結果=result,
                        網站="LeetCode",
                        網址=f"{BASE_URL}/problems/{slug}/description/",
                        id=sub['id'],
                    ))
                    
                break # Only fetching first page (20 limit) per question
                
            sleep(randint(5, 10) / 10.0) # sleep 0.5 ~ 1 sec

        return raw_data

    @property
    def supports_code_fetch(self) -> bool:
        return True

    def fetch_code(self, submission_id: int) -> str | None:
        loggin_session = self._get_authenticated_session()
        BASE_URL = 'https://leetcode.com'

        query = """
        query submissionDetails($submissionId: Int!) {
            submissionDetails(submissionId: $submissionId) {
                code
            }
        }
        """

        payload = {
            "query": query,
            "variables": {
                "submissionId": submission_id
            },
            "operationName": "submissionDetails"
        }

        while True:
            try:
                res = loggin_session.post(f"{BASE_URL}/graphql/", json=payload)
                
                if res.status_code == 429:
                    wait_time = uniform(3, 5)
                    logging.warning(f"LeetCode code fetch 429 Rate Limit hit. Waiting for {wait_time:.2f} seconds...")
                    sleep(wait_time)
                    continue
                
                if res.status_code != 200:
                    logging.error(f"<LeetCode> Failed to fetch code for submission {submission_id}: HTTP {res.status_code}")
                    return None

                data = res.json()
                details = data.get("data", {}).get("submissionDetails") or data.get("submissionDetails")
                
                if not details or not details.get("code"):
                    logging.warning(f"<LeetCode> No code found in response for submission {submission_id}")
                    return None

                return details.get("code")

            except Exception as e:
                logging.error(f"<LeetCode> Error fetching code for submission {submission_id}: {e}")
                return None
