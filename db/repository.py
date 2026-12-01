from typing import List, Dict, Any, Optional, Tuple
from datetime import date
import math
from sqlalchemy.orm import Session
from sqlalchemy import func, desc, asc

from .models import ETFFund, ETFHolding, ETFNav
from collectors.base import ETFPayload
from collectors.twse_nav import NavItem


class ETFRepository:
    def __init__(self, session: Session):
        self.session = session

    def save_etf_payload(self, payload: ETFPayload) -> int:
        """
        儲存或更新 ETF 基本資訊與當日成分股明細 (Upsert)
        不同日期的資料會完整保留累積，只有同一 ETF 在同一日期的資料會被覆蓋更新
        """
        fund = self.session.query(ETFFund).filter_by(etf_code=payload.etf_code).first()
        if not fund:
            fund = ETFFund(
                etf_code=payload.etf_code,
                name=payload.etf_name,
                issuer=payload.issuer,
                category=payload.category,
            )
            self.session.add(fund)
            self.session.flush()
        else:
            fund.name = payload.etf_name
            fund.issuer = payload.issuer

        # 依 stock_code 去重並累加重複項（防止上游資料重複觸發 UniqueConstraint）
        merged_holdings: Dict[str, Any] = {}
        for item in payload.holdings:
            key = item.stock_code.strip()
            if key not in merged_holdings:
                merged_holdings[key] = {
                    "stock_code": key,
                    "stock_name": item.stock_name,
                    "shares": item.shares,
                    "weight": item.weight,
                    "market_value": item.market_value,
                }
            else:
                merged_holdings[key]["weight"] += item.weight
                if item.shares is not None:
                    prev_shares = merged_holdings[key]["shares"] or 0.0
                    merged_holdings[key]["shares"] = prev_shares + item.shares
                if item.market_value is not None:
                    prev_mv = merged_holdings[key]["market_value"] or 0.0
                    merged_holdings[key]["market_value"] = prev_mv + item.market_value

        try:
            # 只刪除「當天、該 ETF」的既有持股紀錄，歷史日期的資料永遠保留
            self.session.query(ETFHolding).filter(
                ETFHolding.etf_code == payload.etf_code,
                ETFHolding.record_date == payload.record_date,
            ).delete()

            saved_count = 0
            for item in merged_holdings.values():
                holding = ETFHolding(
                    etf_code=payload.etf_code,
                    record_date=payload.record_date,
                    stock_code=item["stock_code"],
                    stock_name=item["stock_name"],
                    shares=item["shares"],
                    weight=item["weight"],
                    market_value=item["market_value"],
                )
                self.session.add(holding)
                saved_count += 1

            self.session.commit()
            return saved_count
        except Exception:
            self.session.rollback()
            raise

    def save_navs_batch(self, nav_items: List[NavItem]) -> int:
        """
        批次儲存或更新 ETF 每日淨值紀錄 (Upsert)
        不同日期的淨值永久保留累加，同一天重複抓取會更新
        """
        saved = 0
        for item in nav_items:
            # 確保 ETF 基本主檔存在
            fund = self.session.query(ETFFund).filter_by(etf_code=item.etf_code).first()
            if not fund:
                fund = ETFFund(
                    etf_code=item.etf_code,
                    name=item.etf_name or f"ETF-{item.etf_code}",
                    issuer="國內投信",
                )
                self.session.add(fund)
                self.session.flush()

            # 查詢當日是否已有淨值紀錄
            nav_record = (
                self.session.query(ETFNav)
                .filter(
                    ETFNav.etf_code == item.etf_code,
                    ETFNav.record_date == item.record_date
                )
                .first()
            )

            if not nav_record:
                nav_record = ETFNav(
                    etf_code=item.etf_code,
                    record_date=item.record_date,
                    nav=item.nav,
                    close_price=item.close_price,
                    premium_discount_pct=item.premium_discount_pct,
                    prev_nav=item.prev_nav,
                )
                self.session.add(nav_record)
            else:
                nav_record.nav = item.nav
                nav_record.close_price = item.close_price
                nav_record.premium_discount_pct = item.premium_discount_pct
                nav_record.prev_nav = item.prev_nav

            saved += 1

        try:
            self.session.commit()
            return saved
        except Exception:
            self.session.rollback()
            raise

    def get_latest_nav(self, etf_code: str) -> Optional[ETFNav]:
        """
        取得某檔 ETF 最新的淨值與折溢價紀錄
        """
        return (
            self.session.query(ETFNav)
            .filter(ETFNav.etf_code == etf_code)
            .order_by(desc(ETFNav.record_date))
            .first()
        )

    def get_nav_history(self, etf_code: str, limit: int = 30) -> List[ETFNav]:
        """
        取得某檔 ETF 歷史淨值與市價走勢清單
        """
        return (
            self.session.query(ETFNav)
            .filter(ETFNav.etf_code == etf_code)
            .order_by(desc(ETFNav.record_date))
            .limit(limit)
            .all()
        )

    def get_available_dates(self, etf_code: str) -> List[date]:
        """
        取得特定 ETF 在資料庫中存在哪些持股歷史日期
        """
        dates = (
            self.session.query(ETFHolding.record_date)
            .filter(ETFHolding.etf_code == etf_code)
            .distinct()
            .order_by(desc(ETFHolding.record_date))
            .all()
        )
        return [d[0] for d in dates]

    def get_latest_holdings(self, etf_code: str, target_date: Optional[date] = None) -> List[ETFHolding]:
        """
        取得特定 ETF 在特定日期（預設最新日期）的持股明細
        """
        if target_date is None:
            target_date = (
                self.session.query(func.max(ETFHolding.record_date))
                .filter(ETFHolding.etf_code == etf_code)
                .scalar()
            )
        if not target_date:
            return []

        return (
            self.session.query(ETFHolding)
            .filter(ETFHolding.etf_code == etf_code, ETFHolding.record_date == target_date)
            .order_by(desc(ETFHolding.weight))
            .all()
        )

    def get_stock_history_in_etf(
        self,
        etf_code: str,
        stock_keyword: str,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        查詢某檔個股在某檔 ETF 中的歷史持股權重與股數變動軌跡
        """
        q = (
            self.session.query(
                ETFHolding.record_date,
                ETFHolding.stock_code,
                ETFHolding.stock_name,
                ETFHolding.weight,
                ETFHolding.shares,
            )
            .filter(
                ETFHolding.etf_code == etf_code,
                (ETFHolding.stock_name.contains(stock_keyword, autoescape=True))
                | (ETFHolding.stock_code == stock_keyword.upper())
                | (ETFHolding.stock_code == stock_keyword),
            )
            .order_by(asc(ETFHolding.record_date))
        )
        if limit is not None:
            q = q.limit(limit)
        results = q.all()
        return [
            {
                "record_date": r.record_date.strftime("%Y-%m-%d"),
                "stock_code": r.stock_code,
                "stock_name": r.stock_name,
                "weight": r.weight,
                "shares": r.shares,
            }
            for r in results
        ]

    def compare_etf_dates(self, etf_code: str, date_old: date, date_new: date) -> Dict[str, Any]:
        """
        比對兩個歷史日期間的持股權重增減與成分股進出 (換股分析)
        """
        old_holdings = {h.stock_code: h for h in self.get_latest_holdings(etf_code, date_old)}
        new_holdings = {h.stock_code: h for h in self.get_latest_holdings(etf_code, date_new)}

        all_codes = set(old_holdings.keys()) | set(new_holdings.keys())
        diffs = []
        added = []
        removed = []

        for code in all_codes:
            old_h = old_holdings.get(code)
            new_h = new_holdings.get(code)

            if old_h and new_h:
                w_diff = round(new_h.weight - old_h.weight, 4)
                diffs.append({
                    "stock_code": code,
                    "stock_name": new_h.stock_name,
                    "old_weight": old_h.weight,
                    "new_weight": new_h.weight,
                    "diff": w_diff,
                })
            elif not old_h and new_h:
                added.append({"stock_code": code, "stock_name": new_h.stock_name, "weight": new_h.weight})
            elif old_h and not new_h:
                removed.append({"stock_code": code, "stock_name": old_h.stock_name, "weight": old_h.weight})

        diffs.sort(key=lambda x: abs(x["diff"]), reverse=True)
        return {
            "diffs": diffs,
            "added": added,
            "removed": removed,
        }

    def find_stock_across_etfs(self, stock_keyword: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        跨 ETF 查詢最新持股
        """
        subq = (
            self.session.query(
                ETFHolding.etf_code,
                func.max(ETFHolding.record_date).label("max_date")
            )
            .group_by(ETFHolding.etf_code)
            .subquery()
        )

        q = (
            self.session.query(
                ETFHolding.etf_code,
                ETFFund.name.label("etf_name"),
                ETFHolding.record_date,
                ETFHolding.stock_code,
                ETFHolding.stock_name,
                ETFHolding.weight,
                ETFHolding.shares,
            )
            .join(ETFFund, ETFFund.etf_code == ETFHolding.etf_code)
            .join(
                subq,
                (ETFHolding.etf_code == subq.c.etf_code) & (ETFHolding.record_date == subq.c.max_date)
            )
            .filter(
                (ETFHolding.stock_name.contains(stock_keyword, autoescape=True))
                | (ETFHolding.stock_code == stock_keyword.upper())
                | (ETFHolding.stock_code == stock_keyword)
            )
            .order_by(desc(ETFHolding.weight))
        )
        if limit is not None:
            q = q.limit(limit)
        results = q.all()

        return [
            {
                "etf_code": r.etf_code,
                "etf_name": r.etf_name,
                "record_date": r.record_date.strftime("%Y-%m-%d"),
                "stock_name": r.stock_name,
                "stock_code": r.stock_code,
                "weight": r.weight,
                "shares": r.shares,
            }
            for r in results
        ]

    def backfill_stock_codes(self, name_to_code: Dict[str, str], resolve_fn=None) -> int:
        """
        補齊 etf_holdings 中 stock_code 仍為名稱（stock_code == stock_name）的股票代號
        """
        rows = (
            self.session.query(ETFHolding)
            .filter(ETFHolding.stock_code == ETFHolding.stock_name)
            .all()
        )
        if not rows:
            return 0

        target_etfs = {r.etf_code for r in rows}
        existing_keys = set(
            self.session.query(ETFHolding.etf_code, ETFHolding.record_date, ETFHolding.stock_code)
            .filter(ETFHolding.etf_code.in_(target_etfs))
            .all()
        )

        updated = 0
        for row in rows:
            raw_name = row.stock_name.strip()
            new_code = resolve_fn(raw_name, fallback=raw_name) if resolve_fn else name_to_code.get(raw_name)
            if not new_code or new_code == row.stock_code:
                continue
            key = (row.etf_code, row.record_date, new_code)
            if key in existing_keys:
                continue
            existing_keys.discard((row.etf_code, row.record_date, row.stock_code))
            existing_keys.add(key)
            row.stock_code = new_code
            updated += 1

        if updated:
            try:
                self.session.commit()
            except Exception:
                self.session.rollback()
                raise
        return updated

    def build_knowledge_graph(
        self,
        etf_code: Optional[str] = None,
        stock_keyword: Optional[str] = None,
        category: Optional[str] = None,
        min_weight: float = 0.0,
        top_etfs: int = 30,
        top_holdings_per_etf: int = 15,
    ) -> Dict[str, Any]:
        """
        建構最新一期 ETF 與成分股之雙分知識圖譜 (Nodes + Links)，支援：
        1. 指定 etf_code：標註該 ETF 與其所有成分股關聯
        2. 指定 stock_keyword：標註符合該股票代號/名稱的成分股與所有持有它的 ETF
        3. 全市場總覽：取前 top_etfs 檔 ETF 及其前 top_holdings_per_etf 大持股串聯成星圖
        """
        subq_holding = (
            self.session.query(
                ETFHolding.etf_code,
                func.max(ETFHolding.record_date).label("max_date"),
            )
            .group_by(ETFHolding.etf_code)
            .subquery()
        )

        clean_etf = etf_code.strip().upper() if etf_code else None
        clean_stock = stock_keyword.strip() if stock_keyword else None
        clean_cat = category.strip() if category else None
        raw_min_w = float(min_weight)
        if not math.isfinite(raw_min_w):
            raise ValueError("min_weight must be a finite number.")
        safe_min_w = max(0.0, min(raw_min_w, 100.0))
        safe_top_etfs = max(1, min(int(top_etfs), 80))
        safe_top_holdings = max(1, min(int(top_holdings_per_etf), 200))

        base_q = (
            self.session.query(ETFHolding, ETFFund)
            .join(ETFFund, ETFFund.etf_code == ETFHolding.etf_code)
            .join(
                subq_holding,
                (ETFHolding.etf_code == subq_holding.c.etf_code)
                & (ETFHolding.record_date == subq_holding.c.max_date),
            )
        )
        if clean_cat:
            base_q = base_q.filter(ETFFund.category.contains(clean_cat, autoescape=True))
        if safe_min_w > 0:
            base_q = base_q.filter(ETFHolding.weight >= safe_min_w)

        mode = "market_overview"
        focus_info: Dict[str, Any] = {"type": None, "id": None, "label": None}

        if clean_etf:
            mode = "etf_focus"
            rows = (
                base_q.filter(ETFHolding.etf_code == clean_etf)
                .order_by(desc(ETFHolding.weight))
                .limit(safe_top_holdings)
                .all()
            )
            fund = self.session.query(ETFFund).filter_by(etf_code=clean_etf).first()
            focus_info = {
                "type": "etf",
                "id": f"etf:{clean_etf}",
                "label": f"{clean_etf} {fund.name}" if fund else clean_etf,
            }
        elif clean_stock:
            mode = "stock_focus"
            rows = (
                base_q.filter(
                    (ETFHolding.stock_name.contains(clean_stock, autoescape=True))
                    | (ETFHolding.stock_code == clean_stock.upper())
                    | (ETFHolding.stock_code == clean_stock)
                )
                .order_by(desc(ETFHolding.weight))
                .limit(300)
                .all()
            )
            if rows:
                first_h = rows[0][0]
                focus_info = {
                    "type": "stock",
                    "id": f"stock:{first_h.stock_code}",
                    "label": f"{first_h.stock_code} {first_h.stock_name}".strip(),
                }
            else:
                focus_info = {"type": "stock", "id": None, "label": clean_stock}
        else:
            # 市場總覽：選出成分股最豐富的 top_etfs 檔 ETF，各取前 top_holdings_per_etf 檔持股
            etf_rank_q = (
                self.session.query(
                    ETFHolding.etf_code,
                    func.count(ETFHolding.id).label("cnt"),
                )
                .join(ETFFund, ETFFund.etf_code == ETFHolding.etf_code)
                .join(
                    subq_holding,
                    (ETFHolding.etf_code == subq_holding.c.etf_code)
                    & (ETFHolding.record_date == subq_holding.c.max_date),
                )
            )
            if clean_cat:
                etf_rank_q = etf_rank_q.filter(ETFFund.category.contains(clean_cat, autoescape=True))
            if safe_min_w > 0:
                etf_rank_q = etf_rank_q.filter(ETFHolding.weight >= safe_min_w)
            selected_etfs = [
                r[0]
                for r in etf_rank_q.group_by(ETFHolding.etf_code)
                .order_by(desc("cnt"))
                .limit(safe_top_etfs)
                .all()
            ]
            if not selected_etfs:
                return {
                    "mode": mode,
                    "focus": focus_info,
                    "summary": {"etf_count": 0, "stock_count": 0, "link_count": 0, "total_weight_shown": 0.0},
                    "nodes": [],
                    "links": [],
                }

            # 使用 SQL 視窗函式於資料庫端直接限制每檔 ETF 的前 N 大持股，避免載入過多 ORM 物件
            ranked_subq = (
                self.session.query(
                    ETFHolding.id.label("holding_id"),
                    func.row_number()
                    .over(partition_by=ETFHolding.etf_code, order_by=desc(ETFHolding.weight))
                    .label("rn"),
                )
                .join(
                    subq_holding,
                    (ETFHolding.etf_code == subq_holding.c.etf_code)
                    & (ETFHolding.record_date == subq_holding.c.max_date),
                )
                .filter(ETFHolding.etf_code.in_(selected_etfs))
            )
            if safe_min_w > 0:
                ranked_subq = ranked_subq.filter(ETFHolding.weight >= safe_min_w)
            ranked_subq = ranked_subq.subquery()

            rows = (
                self.session.query(ETFHolding, ETFFund)
                .join(ETFFund, ETFFund.etf_code == ETFHolding.etf_code)
                .join(ranked_subq, ETFHolding.id == ranked_subq.c.holding_id)
                .filter(ranked_subq.c.rn <= safe_top_holdings)
                .order_by(ETFHolding.etf_code, desc(ETFHolding.weight))
                .all()
            )

        # 批次查詢相關 ETF 的最新淨值
        etf_codes_in_graph = {f.etf_code for _, f in rows}
        nav_map: Dict[str, ETFNav] = {}
        if etf_codes_in_graph:
            subq_nav = (
                self.session.query(ETFNav.etf_code, func.max(ETFNav.record_date).label("max_date"))
                .filter(ETFNav.etf_code.in_(etf_codes_in_graph))
                .group_by(ETFNav.etf_code)
                .subquery()
            )
            for nav_row in (
                self.session.query(ETFNav)
                .join(
                    subq_nav,
                    (ETFNav.etf_code == subq_nav.c.etf_code) & (ETFNav.record_date == subq_nav.c.max_date),
                )
                .all()
            ):
                nav_map[nav_row.etf_code] = nav_row

        etf_nodes: Dict[str, Dict[str, Any]] = {}
        stock_nodes: Dict[str, Dict[str, Any]] = {}
        links: List[Dict[str, Any]] = []

        for h, f in rows:
            etf_id = f"etf:{f.etf_code}"
            stock_id = f"stock:{h.stock_code}"

            if etf_id not in etf_nodes:
                nav_item = nav_map.get(f.etf_code)
                etf_nodes[etf_id] = {
                    "id": etf_id,
                    "node_type": "etf",
                    "code": f.etf_code,
                    "name": f.name,
                    "issuer": f.issuer,
                    "category": f.category,
                    "record_date": h.record_date.strftime("%Y-%m-%d"),
                    "degree": 0,
                    "total_weight": 0.0,
                    "nav": nav_item.nav if nav_item else None,
                    "close_price": nav_item.close_price if nav_item else None,
                    "premium_discount_pct": nav_item.premium_discount_pct if nav_item else None,
                    "is_focus": (etf_id == focus_info.get("id")),
                }

            if stock_id not in stock_nodes:
                stock_nodes[stock_id] = {
                    "id": stock_id,
                    "node_type": "stock",
                    "code": h.stock_code,
                    "name": h.stock_name,
                    "degree": 0,
                    "total_weight": 0.0,
                    "max_weight": 0.0,
                    "is_focus": (stock_id == focus_info.get("id")),
                }

            etf_nodes[etf_id]["degree"] += 1
            etf_nodes[etf_id]["total_weight"] = round(etf_nodes[etf_id]["total_weight"] + h.weight, 4)
            stock_nodes[stock_id]["degree"] += 1
            stock_nodes[stock_id]["total_weight"] = round(stock_nodes[stock_id]["total_weight"] + h.weight, 4)
            if h.weight > stock_nodes[stock_id]["max_weight"]:
                stock_nodes[stock_id]["max_weight"] = round(h.weight, 4)

            links.append({
                "source": etf_id,
                "target": stock_id,
                "weight": round(h.weight, 4),
                "shares": h.shares,
                "record_date": h.record_date.strftime("%Y-%m-%d"),
            })

        nodes = list(etf_nodes.values()) + list(stock_nodes.values())
        return {
            "mode": mode,
            "focus": focus_info,
            "summary": {
                "etf_count": len(etf_nodes),
                "stock_count": len(stock_nodes),
                "link_count": len(links),
                "total_weight_shown": round(sum(l["weight"] for l in links), 2),
            },
            "nodes": nodes,
            "links": links,
        }
