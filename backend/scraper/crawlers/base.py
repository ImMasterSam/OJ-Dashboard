from abc import ABC, abstractmethod
from dataclasses import dataclass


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
