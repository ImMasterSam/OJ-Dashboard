import json
import logging
from time import sleep

import requests
from scraper.chrome_profile import create_chrome_driver
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By

from .base import OnlineJudgeFetcher, Submission


class TOJFetcher(OnlineJudgeFetcher):
    def fetch(self) -> list[Submission]:
        # 爬蟲瀏覽器參數設定
        chrome_options = Options()
        # chrome_options.add_argument('--disable-gpu')  # 禁用 GPU 加速
        chrome_options.add_argument('--no-sandbox')
        chrome_options.add_argument('--disable-dev-shm-usage')
        chrome_options.add_argument("--headless")

        # 啟動 Webdriver
        browser = create_chrome_driver(webdriver.Chrome, options=chrome_options)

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
