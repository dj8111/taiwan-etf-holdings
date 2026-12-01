"""
Taiwan Stock Name -> Stock Code Resolver
Fetches official TWSE ISIN lists (上市 strMode=2, 上櫃 strMode=4, 興櫃 strMode=5)
and maps stock names (e.g. '台積電', '啟碁') to canonical ticker codes ('2330', '6285').
"""

import re
from typing import Dict, Optional
import requests
from bs4 import BeautifulSoup


class StockCodeResolver:
    """
    從臺灣證券交易所 ISIN 系統取得上市、上櫃、興櫃有價證券名稱與代號對照表
    """

    ISIN_URLS = (
        "https://isin.twse.com.tw/isin/C_public.jsp?strMode=2",  # 上市
        "https://isin.twse.com.tw/isin/C_public.jsp?strMode=4",  # 上櫃
        "https://isin.twse.com.tw/isin/C_public.jsp?strMode=5",  # 興櫃
    )

    def __init__(self, auto_load: bool = False):
        self._name_to_code: Dict[str, str] = {}
        self._loaded = False
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        }
        if auto_load:
            self.load()

    def load(self, force: bool = False) -> Dict[str, str]:
        """
        載入並快取官方 ISIN 證券名稱 -> 代號對照表（排除權證）
        """
        if self._loaded and not force:
            return self._name_to_code

        mapping: Dict[str, str] = {}
        for url in self.ISIN_URLS:
            try:
                resp = requests.get(url, headers=self.headers, timeout=30)
                if resp.status_code != 200:
                    continue
                # TWSE ISIN 頁面採用 MS950 (cp950) 編碼，使用 cp950 可正確解碼如「啟碁」等字元
                html = resp.content.decode("cp950", errors="replace")
                soup = BeautifulSoup(html, "html.parser")

                current_section = ""
                for tr in soup.find_all("tr"):
                    tds = [td.get_text(strip=True) for td in tr.find_all("td")]
                    if len(tds) == 1:
                        current_section = tds[0]
                        continue
                    if len(tds) < 6 or "權證" in current_section:
                        continue

                    parts = re.split(r"[\s\u3000]+", tds[0], maxsplit=1)
                    if len(parts) != 2:
                        continue
                    code, name = parts[0].strip().upper(), parts[1].strip()
                    if code and name and name not in mapping:
                        mapping[name] = code
            except Exception as exc:
                print(f"[!] 載入 ISIN 對照表失敗 ({url}): {exc}")

        if mapping:
            self._name_to_code = mapping
            self._loaded = True
        return self._name_to_code

    def resolve(self, stock_name: str, fallback: Optional[str] = None) -> str:
        """
        依股票名稱查詢對應代號；若查無（如海外股市標的或債券）則回傳 fallback 或原名稱
        """
        if not self._loaded:
            self.load()
        cleaned = (stock_name or "").strip()
        if cleaned in self._name_to_code:
            return self._name_to_code[cleaned]
        return fallback if fallback is not None else cleaned


_DEFAULT_RESOLVER: Optional[StockCodeResolver] = None


def get_default_resolver() -> StockCodeResolver:
    """
    取得共用單例 StockCodeResolver，避免批次抓取時重複下載 ISIN 對照表
    """
    global _DEFAULT_RESOLVER
    if _DEFAULT_RESOLVER is None:
        _DEFAULT_RESOLVER = StockCodeResolver()
    return _DEFAULT_RESOLVER

