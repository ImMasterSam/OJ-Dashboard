import datetime
import json
import logging

import requests

from .base import OnlineJudgeFetcher, Submission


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
