"""
Taiwan & Foreign Stock Name -> Stock Code Resolver
1. Taiwan stocks: TWSE ISIN lists (上市 strMode=2, 上櫃 strMode=4, 興櫃 strMode=5)
2. Foreign stocks: persistent cache (data/foreign_ticker_cache.json) + SEC EDGAR company_tickers.json
"""

import json
import os
import re
import threading
import time
from typing import Dict, Optional
import requests
from bs4 import BeautifulSoup

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_FOREIGN_CACHE_PATH = os.path.join(BASE_DIR, "data", "foreign_ticker_cache.json")


def _normalize_en_name(name: str) -> str:
    s = name.upper().strip()
    s = re.sub(r"\s*/\s*(?:THE|[A-Z]{2,3})$", "", s)
    s = re.sub(r"\s*[-/]\s*(?:CL|CLASS)?\s*[A-Z]\b(?:\s+CMN)?", "", s)
    s = re.sub(r"\s+(?:CL|CLASS)\s+[A-Z](?:\s+CMN)?\b", "", s)
    s = re.sub(r"\s+CMN\b", "", s)
    s = s.replace("'", "").replace("’", "")
    s = re.sub(r"[.,\"&()]+", " ", s)
    suffixes = {
        "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "LTD", "LIMITED",
        "PLC", "NV", "SA", "AG", "SE", "LP", "LLC", "HOLDINGS", "HOLDING",
        "HOLDI", "HOLD", "GROUP", "GRP", "COMPANY", "PUBLIC", "THE",
    }
    words = s.split()
    while len(words) > 1 and words[-1] in suffixes:
        words.pop()
    return " ".join(words)


class StockCodeResolver:
    """
    從臺灣證交所 ISIN、本地海外代號快取及美國 SEC 公開清單解析股票名稱對應的上市代號
    """

    ISIN_URLS = (
        "https://isin.twse.com.tw/isin/C_public.jsp?strMode=2",  # 上市
        "https://isin.twse.com.tw/isin/C_public.jsp?strMode=4",  # 上櫃
        "https://isin.twse.com.tw/isin/C_public.jsp?strMode=5",  # 興櫃
    )
    SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

    def __init__(
        self,
        auto_load: bool = False,
        foreign_cache_path: str = DEFAULT_FOREIGN_CACHE_PATH,
    ):
        self._name_to_code: Dict[str, str] = {}
        self._foreign_cache: Dict[str, str] = {}
        self._sec_norm_to_code: Dict[str, str] = {}
        self._loaded = False
        self._last_attempt_time = 0.0
        self._lock = threading.RLock()
        self.foreign_cache_path = foreign_cache_path
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        }
        if auto_load:
            self.load()

    def _load_foreign_cache(self) -> Dict[str, str]:
        cache: Dict[str, str] = {}
        if os.path.exists(self.foreign_cache_path):
            try:
                with open(self.foreign_cache_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                for k, v in raw.items():
                    if k and v:
                        cache[k.strip()] = str(v).strip().upper()
                        cache[k.strip().upper()] = str(v).strip().upper()
            except Exception as exc:
                print(f"[!] 讀取海外股票代號快取失敗: {exc}")
        self._foreign_cache = cache
        return cache

    def _load_sec_tickers(self) -> Dict[str, str]:
        sec_map: Dict[str, str] = {}
        try:
            resp = requests.get(
                self.SEC_TICKERS_URL,
                headers={"User-Agent": "TaiwanETFResearch/1.0 contact@example.com"},
                timeout=15,
            )
            if resp.status_code == 200:
                for item in resp.json().values():
                    ticker = str(item.get("ticker", "")).strip().upper()
                    title = str(item.get("title", "")).strip().upper()
                    if not ticker or not title:
                        continue
                    sec_map.setdefault(title, ticker)
                    norm = _normalize_en_name(title)
                    if norm:
                        sec_map.setdefault(norm, ticker)
        except Exception as exc:
            print(f"[!] 載入 SEC 美股對照表失敗: {exc}")
        self._sec_norm_to_code = sec_map
        return sec_map

    def load(self, force: bool = False, include_sec: bool = True) -> Dict[str, str]:
        """
        載入並快取台股 ISIN + 海外股票代號快取 + SEC 美股清單，回傳合併對照表
        """
        with self._lock:
            if self._loaded and not force:
                return self.get_combined_map()
            # 防止上游網路失敗時於單次批次迴圈中重複請求
            if not force and self._last_attempt_time > 0.0 and (time.monotonic() - self._last_attempt_time) < 60.0:
                return self.get_combined_map()
            self._last_attempt_time = time.monotonic()

            self._load_foreign_cache()
            if include_sec:
                self._load_sec_tickers()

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
            return self.get_combined_map()

    def get_combined_map(self) -> Dict[str, str]:
        combined: Dict[str, str] = {}
        combined.update(self._sec_norm_to_code)
        combined.update(self._foreign_cache)
        combined.update(self._name_to_code)
        return combined

    def resolve(self, stock_name: str, fallback: Optional[str] = None) -> str:
        """
        依股票名稱查詢對應上市代號（優先順序：台股 ISIN -> 海外快取 -> SEC 美股清單）
        """
        if not self._loaded:
            self.load()
        cleaned = (stock_name or "").strip()
        if not cleaned:
            return fallback if fallback is not None else cleaned

        if cleaned in self._name_to_code:
            return self._name_to_code[cleaned]
        if cleaned in self._foreign_cache:
            return self._foreign_cache[cleaned]
        upper = cleaned.upper()
        if upper in self._foreign_cache:
            return self._foreign_cache[upper]
        if upper in self._sec_norm_to_code:
            return self._sec_norm_to_code[upper]
        norm = _normalize_en_name(cleaned)
        if norm and norm in self._sec_norm_to_code:
            return self._sec_norm_to_code[norm]

        return fallback if fallback is not None else cleaned


_DEFAULT_RESOLVER: Optional[StockCodeResolver] = None
_DEFAULT_RESOLVER_LOCK = threading.Lock()


def get_default_resolver() -> StockCodeResolver:
    """
    取得共用單例 StockCodeResolver，避免批次抓取時重複下載對照表
    """
    global _DEFAULT_RESOLVER
    with _DEFAULT_RESOLVER_LOCK:
        if _DEFAULT_RESOLVER is None:
            _DEFAULT_RESOLVER = StockCodeResolver()
        return _DEFAULT_RESOLVER
