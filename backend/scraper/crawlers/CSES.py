import datetime
import logging
import os
import pickle
import urllib.parse

import requests
from bs4 import BeautifulSoup

from .base import OnlineJudgeFetcher, Submission


class CSESFetcher(OnlineJudgeFetcher):

    BASE_URL = "https://cses.fi"
    COOKIE_PATH = "data/cses_cookies.pkl"
    REQUEST_TIMEOUT = 15
    _NEUTRAL_TASK_SCORE_CLASSES = frozenset({"task-score", "icon"})

    _cached_session: requests.Session | None = None

    def _get_authenticated_session(self, force_login: bool = False) -> requests.Session:
        """
        取得已認證的 CSES requests.Session。策略：
        1. 回傳已快取的 instance session（若有且未要求強制重新登入）
        2. 嘗試從磁碟載入已儲存的 cookie 並驗證是否仍有效
        3. 都失敗才透過純 requests 表單重新登入
        """
        if not force_login and self._cached_session is not None:
            return self._cached_session

        if not force_login:
            session = self._try_load_saved_cookies()
            if session is not None:
                self._cached_session = session
                return session

        session = self._requests_login()
        self._cached_session = session
        return session

    @staticmethod
    def _build_session(cookies: list[dict]) -> requests.Session:
        session = requests.Session()
        for cookie in cookies:
            session.cookies.set(cookie["name"], cookie["value"])
        return session

    @staticmethod
    def _is_authenticated_html(soup: BeautifulSoup) -> bool:
        """檢查 CSES 頁面 HTML 是否包含已登入標記。"""
        account_link = soup.find("a", class_="account")
        if account_link is not None:
            account_path = urllib.parse.urlparse((account_link.get("href") or "").strip()).path.lower()
            if account_path.startswith("/login"):
                return False
            if account_path.startswith("/user/"):
                return True

        for link in soup.find_all("a", href=True):
            link_path = urllib.parse.urlparse((link.get("href") or "").strip()).path.lower()
            if link_path == "/logout" or link_path.startswith("/logout/"):
                return True

        return False

    def _verify_session(self, session: requests.Session) -> bool:
        """透過輕量首頁請求檢查 CSES session 是否仍處於登入狀態。"""
        try:
            res = session.get(f"{self.BASE_URL}/", timeout=self.REQUEST_TIMEOUT)
            if res.status_code != 200:
                return False
            soup = BeautifulSoup(res.text, "lxml")
            return self._is_authenticated_html(soup)
        except Exception as e:
            logging.warning(f"CSES: 驗證 session 時發生錯誤: {e}")
            return False

    def _save_cookies(self, session: requests.Session) -> None:
        cookies = [
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path,
            }
            for cookie in session.cookies
        ]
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
            if not isinstance(cookies, list) or not cookies:
                logging.info("CSES: 已儲存的 cookie 格式無效或為空，需要重新登入。")
                return None

            session = self._build_session(cookies)
            if self._verify_session(session):
                logging.info("CSES: 使用已儲存的 cookie 驗證成功。")
                return session

            logging.info("CSES: 已儲存的 cookie 已過期，需要重新登入。")
            return None

        except Exception as e:
            logging.warning(f"CSES: 載入已儲存的 cookie 時發生錯誤: {e}")
            return None

    @staticmethod
    def _extract_login_error(soup: BeautifulSoup) -> str:
        for selector in (".content p span.error", ".content p span", ".error"):
            el = soup.select_one(selector)
            if el is not None:
                text = el.get_text(strip=True)
                if text:
                    return text
        return "登入被拒或帳號密碼錯誤"

    def _requests_login(self) -> requests.Session:
        """透過純 requests 取得 csrf_token 並提交登入表單，成功後保存 cookie。"""
        username = self.config.get("Username")
        password = self.config.get("Password")
        if not username or not password:
            error_msg = "Unable to login CSES !!! (缺少 Username 或 Password 設定)"
            print(f"ERROR: {error_msg}")
            logging.error(error_msg)
            raise ValueError(error_msg)

        login_url = f"{self.BASE_URL}/login"
        session = requests.Session()

        login_page = session.get(login_url, timeout=self.REQUEST_TIMEOUT)
        if login_page.status_code != 200:
            error_msg = f"Unable to login CSES !!! (無法開啟登入頁: HTTP {login_page.status_code})"
            print(f"ERROR: {error_msg}")
            logging.error(error_msg)
            raise ValueError(error_msg)

        login_soup = BeautifulSoup(login_page.text, "lxml")
        csrf_input = login_soup.find("input", attrs={"name": "csrf_token"})
        csrf_token = (csrf_input.get("value") or "").strip() if csrf_input is not None else ""
        if not csrf_token:
            error_msg = "Unable to login CSES !!! (無法從登入頁取得 csrf_token)"
            print(f"ERROR: {error_msg}")
            logging.error(error_msg)
            raise ValueError(error_msg)

        res = session.post(
            login_url,
            data={
                "csrf_token": csrf_token,
                "nick": username,
                "pass": password,
            },
            headers={"Referer": login_url},
            timeout=self.REQUEST_TIMEOUT,
        )
        if res.status_code != 200:
            error_msg = f"Unable to login CSES !!! (登入請求失敗: HTTP {res.status_code})"
            print(f"ERROR: {error_msg}")
            logging.error(error_msg)
            raise ValueError(error_msg)

        res_soup = BeautifulSoup(res.text, "lxml")
        final_path = urllib.parse.urlparse(res.url).path.lower()
        if final_path.startswith("/login") or not (
            self._is_authenticated_html(res_soup) or self._verify_session(session)
        ):
            error_message = self._extract_login_error(res_soup)
            print(f"ERROR: Unable to login CSES !!! ({error_message})")
            logging.error(f"Unable to login CSES !!! ({error_message})")
            raise ValueError(f"Unable to login CSES !!! ({error_message})")

        self._save_cookies(session)
        logging.info("CSES: 純 requests 登入成功並已儲存 cookie。")
        return session

    def _fetch_problemset_soup(self) -> tuple[requests.Session, BeautifulSoup]:
        """取得已登入的 /problemset/ 頁面；若 session 失效則強制重登並重試一次。"""
        problemset_url = f"{self.BASE_URL}/problemset/"

        for attempt in range(2):
            force_login = attempt > 0
            session = self._get_authenticated_session(force_login=force_login)
            res = session.get(problemset_url, timeout=self.REQUEST_TIMEOUT)
            if res.status_code == 200:
                soup = BeautifulSoup(res.text, "lxml")
                if self._is_authenticated_html(soup):
                    return session, soup

            if attempt == 0:
                logging.info(
                    f"CSES: /problemset/ 驗證未通過 (HTTP {res.status_code})，嘗試強制重新登入..."
                )
            else:
                error_msg = f"Unable to fetch authenticated CSES problemset page (HTTP {res.status_code})"
                logging.error(error_msg)
                raise ValueError(error_msg)

        raise ValueError("Unable to fetch authenticated CSES problemset page")

    def _is_attempted_task(self, task_elem, task_href: str) -> bool:
        """
        檢查題目的 <span class="task-score ..."> 是否帶有狀態標記
        （除了 task-score 與 icon 之外還有其他 class，如 full / zero / partial）。
        若缺少 task-score 元素，記錄 warning 並保守納入待抓清單。
        """
        score_span = task_elem.find("span", class_="task-score")
        if score_span is None:
            logging.warning(f"CSES: 題目 {task_href} 缺少 task-score 標記，保守納入待抓清單。")
            return True

        classes = set(score_span.get("class") or [])
        return bool(classes - self._NEUTRAL_TASK_SCORE_CLASSES)

    def fetch(self) -> list[Submission]:
        lang_d = {
            "C++ (C++11)": "C++",
            "C++ (C++20)": "C++",
            "PYTHON": "Python",
        }
        result_d = {
            "ACCEPTED": "AC",
            "WRONG ANSWER": "WA",
            "COMPILE ERROR": "CE",
            "RUNTIME ERROR": "RE",
            "TIME LIMIT EXCEEDED": "TLE",
            "MEMORY LIMIT EXCEEDED": "MLE",
            "OUTPUT LIMIT EXCEEDED": "OLE",
        }

        loggin_session, soup = self._fetch_problemset_soup()

        task_elems = soup.find_all(class_="task")
        if not task_elems:
            error_msg = "CSES: 無法在題目列表頁找到任何 .task 元素"
            logging.error(error_msg)
            raise ValueError(error_msg)

        tasks_href = []
        for task_elem in task_elems:
            link = task_elem.find("a", href=True)
            if link is None:
                logging.warning("CSES: 題目列缺少連結，已略過。")
                continue
            task_href = self.BASE_URL + link["href"]
            if self._is_attempted_task(task_elem, task_href):
                tasks_href.append(task_href)

        logging.info(f"CSES: 共 {len(task_elems)} 題，篩選出 {len(tasks_href)} 題已作答題目。")

        raw_data = []

        for task in tasks_href:
            # 取得每一題的 Submissions
            result_link = task.replace("task", "view")
            result_page = loggin_session.get(result_link, timeout=self.REQUEST_TIMEOUT)
            if result_page.status_code != 200:
                logging.error(f"CSES: 無法取得題目提交列表 {result_link}: HTTP {result_page.status_code}")
                continue
            result_page_soup = BeautifulSoup(result_page.text, "lxml")
            submissions_links = [
                self.BASE_URL + link.get("href")
                for link in result_page_soup.find_all(class_="details-link")
                if link.get("href")
            ]

            for sub_link in submissions_links:
                res = loggin_session.get(sub_link, timeout=self.REQUEST_TIMEOUT)
                if res.status_code != 200:
                    logging.error(f"CSES: 無法取得提交詳情 {sub_link}: HTTP {res.status_code}")
                    continue
                soup = BeautifulSoup(res.text, "lxml")
                summary = soup.find(class_="summary-table")

                try:
                    title = summary.find("a").text
                    date_text = summary.find_all("tr")[2].find_all("td")[1].text.strip()
                    date = datetime.datetime.strptime(date_text, "%Y-%m-%d %H:%M:%S %z").astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    lang_text = summary.find_all("tr")[3].find_all("td")[1].text
                    lang = lang_d[lang_text]
                    status = summary.find_all("tr")[4].find_all("td")[1].text
                    id = sub_link.split("/")[-2]

                    if status == "READY":
                        result_text = summary.find_all("tr")[5].find_all("td")[1].text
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
                    logging.error(f"Error occurs on {sub_link}: {e}")

        return raw_data

    @property
    def supports_code_fetch(self) -> bool:
        return True

    def fetch_code(self, submission_id: int) -> str | None:
        """
        從 CSES 提交詳情頁 (https://cses.fi/problemset/result/<id>/) 的
        class="prettyprint" 區塊抓取指定 submission 的程式碼。
        """
        url = f"{self.BASE_URL}/problemset/result/{submission_id}/"

        try:
            soup = None
            for attempt in range(2):
                force_login = attempt > 0
                session = self._get_authenticated_session(force_login=force_login)
                res = session.get(url, timeout=self.REQUEST_TIMEOUT)

                if res.status_code in (401, 403):
                    if attempt == 0:
                        logging.info(
                            f"<CSES> Code fetch unauthorized (HTTP {res.status_code}) for submission {submission_id}, retrying login..."
                        )
                        continue
                    logging.error(
                        f"<CSES> Failed to fetch code for submission {submission_id}: HTTP {res.status_code}"
                    )
                    return None

                if res.status_code != 200:
                    logging.error(
                        f"<CSES> Failed to fetch code for submission {submission_id}: HTTP {res.status_code}"
                    )
                    return None

                page_soup = BeautifulSoup(res.text, "lxml")
                final_path = urllib.parse.urlparse(res.url).path.lower()
                if final_path.startswith("/login") or not self._is_authenticated_html(page_soup):
                    if attempt == 0:
                        logging.info(
                            f"<CSES> Session expired while fetching code for submission {submission_id}, retrying login..."
                        )
                        continue
                    logging.error(
                        f"<CSES> Failed to fetch authenticated code page for submission {submission_id}"
                    )
                    return None

                soup = page_soup
                break

            if soup is None:
                return None

            code_elem = soup.find(class_="prettyprint")
            if code_elem is None:
                logging.warning(
                    f"<CSES> No code element (class='prettyprint') found for submission {submission_id}"
                )
                return None

            code = code_elem.get_text()
            if not code or not code.strip():
                logging.warning(f"<CSES> Empty code content for submission {submission_id}")
                return None

            return code

        except Exception as e:
            logging.error(f"<CSES> Error fetching code for submission {submission_id}: {e}")
            return None
