import datetime
import hashlib
import json
import logging
import os
import pickle
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from random import randint, uniform
from time import monotonic, sleep
from time import time as gettime

import requests
from autokattis import Kattis as KAT
from bs4 import BeautifulSoup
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
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By


@dataclass
class Submission:
    題目名稱: str
    完成時間: str
    程式語言: str
    結果: str
    網站: str
    網址: str
    id: int

    def __post_init__(self):
        import dateutil.parser
        if self.完成時間:
            try:
                dt = dateutil.parser.parse(self.完成時間)
                self.完成時間 = dt.strftime('%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                pass
        
        if self.id is not None:
            try:
                self.id = int(self.id)
            except (ValueError, TypeError):
                pass


def _create_chrome_driver(factory, *args, **kwargs):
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


class OnlineJudgeFetcher(ABC):
    def __init__(self, config: dict[str]):
        self.config = config

    @abstractmethod
    def fetch(self) -> list[Submission]:
        pass

    @property
    def supports_code_fetch(self) -> bool:
        """是否支援抓取 submission 的程式碼。子類別若支援，請 override 為 True。"""
        return False

    def fetch_code(self, submission_id: int) -> str | None:
        """抓取指定 submission 的程式碼。子類別若支援，請 override 此方法。"""
        return None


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

        browser = _create_chrome_driver(webdriver.Chrome, options=chrome_options)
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


class UVaFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        # 從 API 讀取資料
        subs_url = f"https://uhunt.onlinejudge.org/api/subs-user/{self.config['UserId']}"
        subs_res = requests.get(subs_url)
        pb_url = "https://uhunt.onlinejudge.org/api/p"
        pb_res = requests.get(pb_url)

        if(subs_res.status_code != 200 or pb_res.status_code != 200):
            logging.error('<UVa> : Unable to connect to the UVa\'s API :(')

        #將 json 轉為陣列
        sub_js = json.loads(subs_res.text)
        pb_js = json.loads(pb_res.text)

        #建立題目標題字典
        title_d = dict()
        for i in pb_js:
            title_d[i[0]] = {"id":str(i[1]), "title":i[2]}

        # 資料處理
        subs_list = sub_js['subs']
        raw_data = []
        lang_d = {1:"ANSI", 2:"Java", 3:"C++", 4:"Pascal", 5:"C++"}
        result_d = {30:"CE", 40:"RE", 50:"TLE", 60:"MLE", 70:"WA", 80:"WA", 90:"AC"}

        for i in subs_list:

            title = title_d[i[1]]['id'] + " - " + title_d[i[1]]['title']
            lang = lang_d[i[5]]
            un_time = i[4]
            dt = datetime.datetime.fromtimestamp(un_time)
            time = str(dt)

            raw_data.append(Submission(
                題目名稱=title,
                完成時間=time,
                程式語言=lang,
                結果=result_d[i[2]],
                網站="UVa",
                網址=f"https://onlinejudge.org/index.php?option=com_onlinejudge&Itemid=8&page=show_problem&problem={i[1]}",
                id=i[0],
            ))

        return raw_data


class KattisFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        #從 autokattis 引入資料
        kt = KAT(self.config['UserId'], self.config['Password'])

        raw_data = []

        for i in kt.stats():

            title = i['name']
            time = str(i['timestamp'])
            lang = i['language']

            if(i['test_case_passed'] == i['test_case_full']):
                result = "AC"
            else:
                result = "WA"

            raw_data.append(Submission(
                題目名稱=title,
                完成時間=time,
                程式語言=lang,
                結果=result,
                網站="Kattis",
                網址=f"https://open.kattis.com/problems/{i['id']}",
                id=i['link'].split('/')[-1],
            ))

        return raw_data


class TOJFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        # 爬蟲瀏覽器參數設定
        chrome_options = Options()
        # chrome_options.add_argument('--disable-gpu')  # 禁用 GPU 加速
        chrome_options.add_argument('--no-sandbox')
        chrome_options.add_argument('--disable-dev-shm-usage')
        chrome_options.add_argument("--headless")

        # 啟動 Webdriver
        browser = _create_chrome_driver(webdriver.Chrome, options=chrome_options)

        result_d = {
            "state-text-1": "AC",
            "state-text-2": "WA",
            "state-text-3": "WA",
            "state-text-4": "RE",
            "state-text-5": "RE",
            "state-text-6": "TLE",
            "state-text-7": "MLE",
            "state-text-8": "OLE",
            "state-text-9": "CE",
            "state-text-10": "CE",
            "state-text-11": "CE",
            "state-text-12": "CE",
            "state-text-100": "WA",
            "state-text-101": "WA",
            "state-text-102": "WA",
            "state-text-103": "WA",
        }
        raw_data = []

        pageoff = 0
        pagestep = 20

        # 讀取題目名稱
        with open("data/Json/Proset.json") as f:
            proset_d = json.load(f)

        test_res = requests.get(f"https://toj.tfcis.org/oj/chal/?acct_id={self.config['UserId']}")
        if(test_res.status_code != 200):
            logging.error('<TOJ> : Unable to connect to the TOJ :(')
            raise ConnectionError("Unable to connect to the TOJ :(")

        while True:
            
            url = f"https://toj.tfcis.org/oj/chal/?pageoff={pageoff}&acct_id={self.config['UserId']}"
            browser.get(url)
            sleep(1)  # 等待頁面載入

            trs = browser.find_elements(By.TAG_NAME, 'tr')

            if len(trs) <= 2:
                break

            for j in range(len(trs)-2):
                tds = trs[j+2].find_elements(By.TAG_NAME, 'td')

                id = tds[1].text
                title = proset_d[id]
                time = tds[-1].text
                lang = "C++"
                
                state_class = ""
                for cls in tds[3].get_attribute("class").split():
                    if cls.startswith("state-text-"):
                        state_class = cls
                        break
                result = result_d.get(state_class, "WA")

                raw_data.append(Submission(
                    題目名稱=title,
                    完成時間=time,
                    程式語言=lang,
                    結果=result,
                    網站="TOJ",
                    網址=f"https://toj.tfcis.org/oj/pro/{id}/",
                    id=tds[0].text,
                ))

            pageoff += pagestep

        return raw_data


class AtCoderFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        # 從 API 讀取資料
        subs_url = f"https://kenkoooo.com/atcoder/atcoder-api/v3/user/submissions?user={self.config['Username']}&from_second=0"
        subs_res = requests.get(subs_url)
        pb_url = "https://kenkoooo.com/atcoder/resources/problems.json"
        pb_res = requests.get(pb_url)

        if(subs_res.status_code != 200 or pb_res.status_code != 200):
            logging.error('<AtCoder> : Unable to connect to the AtCoder\'s API :(')

        #將 json 轉為陣列
        sub_js = json.loads(subs_res.text)
        pb_js = json.loads(pb_res.text)

        raw_data = []

        # 讀取各 submission 資料
        for sub in sub_js:

            problem_data = list(filter(lambda pb : pb['id'] == sub['problem_id'], pb_js))[0]

            contest_name = sub['contest_id'].upper()
            title = contest_name + " - " + problem_data['title']
            time = datetime.datetime.fromtimestamp(sub['epoch_second']).strftime('%Y-%m-%d %H:%M:%S')
            language = sub['language'].split()[0]
            result = sub['result']
            website = "AtCoder"
            URL = f"https://atcoder.jp/contests/{sub['contest_id']}/tasks/{sub['problem_id']}"

            raw_data.append(Submission(
                題目名稱=title,
                完成時間=time,
                程式語言=language,
                結果=result,
                網站="AtCoder",
                網址=URL,
                id=sub['id'],
            ))
        
        return raw_data


class CodeForcesFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        # CoderForces 專屬 Key & Secret
        KEY = self.config['Key']
        SECRET = self.config['Secret']
        HANDLE = self.config['Handle']

        # 產生湊雜函式
        rand = randint(100000, 999999)
        current_time = int(gettime())
        HASH = hashlib.sha512(f"{rand}/user.status?apiKey={KEY}&handle={HANDLE}&time={current_time}#{SECRET}".encode()).hexdigest()

        # 從 API 讀取資料
        subs_url = f'https://codeforces.com/api/user.status?apiKey={KEY}&handle={HANDLE}&time={current_time}&apiSig={rand}{HASH}'
        subs_res = requests.get(subs_url)

        if(subs_res.status_code != 200):
            logging.error('<CodeForces> : Unable to connect to the CodeForces\'s API :(')

        #將 json 轉為陣列
        sub_js = json.loads(subs_res.text)

        # 字典集
        complier_dict = {"C++17 (GCC 7-32)" : "C++",
                        "GNU C11" : "C++",
                        "C++23 (GCC 14-64, winlibs)" : "C++",
                        "C++23 (GCC 14-64, msys2)" : "C++",
                        "Python 3" : "Python",
                        "PyPy 3" : "Python"}
        result_dict = {"OK" : "AC",
                    "COMPILATION_ERROR" : "CE",
                    "RUNTIME_ERROR" : "RE",
                    "WRONG_ANSWER" : "WA",
                    "PRESENTATION_ERROR" : "WA",
                    "TIME_LIMIT_EXCEEDED" : "TLE",
                    "MEMORY_LIMIT_EXCEEDED" : "MLE",
                    "CHALLENGED" : "WA",
                    "PARTIAL" : "WA"}

        raw_data = []

        # 讀取各 submission 資料
        for sub in sub_js['result']:
            
            title = sub['problem']['name']
            time = datetime.datetime.fromtimestamp(sub['creationTimeSeconds']).strftime('%Y-%m-%d %H:%M:%S')
            
            try:
                language = complier_dict[sub['programmingLanguage']]
                result = result_dict[sub['verdict']]
            except:
                continue

            website = "CodeForces"
            group = "contest" if sub['contestId'] < 10000 else "gym"
            URL = f"https://codeforces.com/{group}/{sub['contestId']}/problem/{sub['problem']['index']}"

            raw_data.append(Submission(
                題目名稱=title,
                完成時間=time,
                程式語言=language,
                結果=result,
                網站="CodeForces",
                網址=URL,
                id=sub['id'],
            ))

        return raw_data

class CSESFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        # 爬蟲瀏覽器參數設定
        chrome_options = Options()
        # chrome_options.add_argument('--disable-gpu')  # 禁用 GPU 加速
        # chrome_options.add_argument('--user-data-dir=C:/Users/USER/AppData/Local/Google/Chrome/User Data') # 使用 Chrome 的使用者資料
        chrome_options.add_argument('--no-sandbox')
        chrome_options.add_argument('--disable-dev-shm-usage')
        chrome_options.add_argument("--headless")

        # 啟動 Webdriver
        browser = _create_chrome_driver(webdriver.Chrome, options=chrome_options)

        BASE_URL = 'https://cses.fi'
        lang_d = {"C++ (C++11)": "C++",
                  "C++ (C++20)": "C++",
                  "PYTHON": "Python",}
        result_d = {"ACCEPTED":"AC",
                    "WRONG ANSWER":"WA",
                    "COMPILE ERROR":"CE",
                    "RUNTIME ERROR":"RE",
                    "TIME LIMIT EXCEEDED":"TLE",
                    "MEMORY LIMIT EXCEEDED":"MLE",
                    "OUTPUT LIMIT EXCEEDED":"OLE"}

        # 進入登入頁面
        browser.get(f"{BASE_URL}/login")

        # 自動使用預設資料進入登入頁面
        username = browser.find_element(By.NAME,'nick')
        password = browser.find_element(By.NAME,'pass')
        username.send_keys(self.config['Username'])
        password.send_keys(self.config['Password'])
        loginButton = browser.find_element(By.XPATH,'/html/body/div[2]/div[2]/div/form/p/input')
        loginButton.click()

        sleep(3)  # 等待頁面載入

        # 檢查是否登入成功
        if browser.current_url == f"{BASE_URL}/login":
            sleep(2)
            error_message = browser.find_element(By.XPATH, '/html/body/div[2]/div[2]/div/p[1]/span').text
            print(f"ERROR: Unable to login CSES !!! ({error_message})")
            logging.error(f"Unable to login CSES !!! ({error_message})")
            raise ValueError(f"Unable to login CSES !!! ({error_message})")

        # 進入解題列表
        browser.get(f"{BASE_URL}/problemset/")
        sleep(3)

        # 保存 cookie
        cookies = browser.get_cookies()
        pickle.dump(cookies, open("data/cses_cookies.pkl", "wb"))
        browser.close()  # 關閉瀏覽器

        raw_data = []

        loggin_session = requests.Session()
        for cookie in cookies:
            loggin_session.cookies.set(cookie['name'], cookie['value'])

        # 取得題目列表 href
        problemset_page = loggin_session.get(f"{BASE_URL}/problemset/")
        soup = BeautifulSoup(problemset_page.text, 'lxml')
        
        tasks_href = [BASE_URL + task.find('a')['href'] for task in soup.find_all(class_='task')]

        for task in tasks_href:

            # 取得每一題的 Submissions
            result_link = task.replace('task', 'view')
            result_page = loggin_session.get(result_link)
            result_page_soup = BeautifulSoup(result_page.text, 'lxml')
            submissions_links = [BASE_URL + link.get('href') for link in result_page_soup.find_all(class_='details-link')]

            for sub_link in submissions_links:

                res = loggin_session.get(sub_link)
                soup = BeautifulSoup(res.text, 'lxml')
                summary = soup.find(class_='summary-table')

                try:
                    title = summary.find('a').text
                    date_text = summary.find_all('tr')[2].find_all('td')[1].text.strip()
                    date = datetime.datetime.strptime(date_text, '%Y-%m-%d %H:%M:%S %z').astimezone().strftime('%Y-%m-%d %H:%M:%S')
                    lang_text = summary.find_all('tr')[3].find_all('td')[1].text
                    lang = lang_d[lang_text]
                    status = summary.find_all('tr')[4].find_all('td')[1].text
                    id = sub_link.split('/')[-2]

                    if status == 'READY':
                        result_text = summary.find_all('tr')[5].find_all('td')[1].text
                        result = result_d[result_text]
                    else:
                        result = result_d[status]
                
                    raw_data.append(Submission(
                        題目名稱=title,
                        完成時間=date,
                        程式語言=lang,
                        結果=result,
                        網站="CSES",
                        網址=task,
                        id=id,
                    ))

                except Exception as e:
                    logging.error(f'Error occurs on {sub_link}: {e}')

        return raw_data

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