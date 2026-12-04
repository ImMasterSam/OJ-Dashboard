from autokattis import Kattis as KAT

from .base import OnlineJudgeFetcher, Submission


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
