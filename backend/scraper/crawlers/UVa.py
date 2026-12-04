import datetime
import json
import logging

import requests

from .base import OnlineJudgeFetcher, Submission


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
