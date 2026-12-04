import datetime
import hashlib
import json
import logging
from random import randint
from time import time as gettime

import requests

from .base import OnlineJudgeFetcher, Submission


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
