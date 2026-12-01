"""
Model Context Protocol (MCP) Server for Taiwan ETF Holdings & Daily NAV.
Directly syncs and queries data from the GitHub repository (dj8111/taiwan-etf-holdings).
"""

import argparse
import math
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import ToolAnnotations
from sqlalchemy import asc, func

from db.models import ETFFund, ETFHolding, ETFNav
from db.repository import ETFRepository
from github_sync import GITHUB_BRANCH, GITHUB_REPO, GitHubDatabaseManager

_ETF_CODE_RE = re.compile(r"^[A-Z0-9]{4,12}$")

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

_SYNC_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


def _parse_int_env(name: str, default: int, min_val: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(min_val, int(raw))
    except ValueError:
        return default


def _validate_etf_code(etf_code: str) -> str:
    cleaned = (etf_code or "").strip().upper()
    if not _ETF_CODE_RE.match(cleaned):
        raise ToolError("Invalid etf_code format; expected 4-12 alphanumeric characters (e.g. '0050', '00401A').")
    return cleaned


def _validate_date(date_str: str, field_name: str = "record_date") -> date:
    cleaned = (date_str or "").strip()
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ToolError(f"Invalid {field_name}; expected YYYY-MM-DD format.") from exc


def _validate_keyword(keyword: str, field_name: str = "keyword", allow_empty: bool = False) -> str:
    cleaned = (keyword or "").strip()
    if not allow_empty and not cleaned:
        raise ToolError(f"{field_name} cannot be empty.")
    if len(cleaned) > 100:
        raise ToolError(f"{field_name} exceeds maximum length of 100 characters.")
    return cleaned


def _clamp_int(value: Optional[int], default: int, min_val: int = 1, max_val: int = 500) -> int:
    if value is None:
        return default
    return max(min_val, min(int(value), max_val))


def create_mcp_server(
    db_manager: Optional[GitHubDatabaseManager] = None,
    force_sync_cooldown_seconds: Optional[int] = None,
) -> MCPServer:
    """
    建立並註冊所有台股 ETF GitHub 查詢 MCP Tools 與 Resources
    """
    ttl = _parse_int_env("ETF_SYNC_TTL_SECONDS", 300, min_val=0)
    cooldown = (
        max(0, int(force_sync_cooldown_seconds))
        if force_sync_cooldown_seconds is not None
        else _parse_int_env("ETF_FORCE_SYNC_COOLDOWN_SECONDS", 30, min_val=0)
    )
    manager = db_manager or GitHubDatabaseManager(
        repo=os.environ.get("ETF_GITHUB_REPO", GITHUB_REPO),
        branch=os.environ.get("ETF_GITHUB_BRANCH", GITHUB_BRANCH),
        ttl_seconds=ttl,
    )
    force_sync_lock = threading.Lock()
    last_force_sync = 0.0

    @asynccontextmanager
    async def _lifespan(_server: MCPServer):
        try:
            yield
        finally:
            manager.close()

    mcp = MCPServer(
        name="taiwan-etf-github",
        title="Taiwan ETF Holdings & NAV (GitHub)",
        description="Query Taiwan ETF daily NAVs, constituent stock holdings, rebalancing diffs, and cross-ETF stock weights directly from GitHub.",
        instructions=(
            "Use these tools to query Taiwan ETF NAVs, stock holdings (with TWSE/foreign ticker codes), "
            "and historical changes sourced directly from the GitHub repository. "
            "Call sync_github_data(force=True) if the user explicitly requests refreshing from GitHub."
        ),
        version="1.0.0",
        lifespan=_lifespan,
    )

    @mcp.tool(annotations=_SYNC_ANNOTATIONS)
    def sync_github_data(force: bool = False) -> Dict[str, Any]:
        """
        Sync the cached ETF SQLite database from GitHub (dj8111/taiwan-etf-holdings).
        Set force=True to bypass TTL and force checking/downloading the latest commit.
        """
        nonlocal last_force_sync
        use_force = bool(force)
        if use_force and cooldown > 0:
            with force_sync_lock:
                elapsed = time.monotonic() - last_force_sync
                if last_force_sync > 0.0 and elapsed < cooldown:
                    raise ToolError(
                        f"Force sync is rate-limited; please wait {int(cooldown - elapsed) + 1}s before retrying."
                    )
                last_force_sync = time.monotonic()

        try:
            info = manager.ensure_synced(force=use_force)
        except Exception as exc:
            raise ToolError(f"Failed to sync from GitHub: {exc}") from exc

        return {
            "repo": info["repo"],
            "branch": info["branch"],
            "sync_result": info["sync_result"],
            "status": info["status"],
        }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_market_stats() -> Dict[str, Any]:
        """
        Get overview statistics of the GitHub ETF database (total ETFs, holdings/NAV coverage, latest dates, and GitHub commit metadata).
        """
        with manager.get_session() as session:
            total_funds = session.query(ETFFund).count()
            total_holdings = session.query(ETFHolding).count()
            total_navs = session.query(ETFNav).count()
            funds_with_holdings = session.query(func.count(func.distinct(ETFHolding.etf_code))).scalar() or 0
            funds_with_nav = session.query(func.count(func.distinct(ETFNav.etf_code))).scalar() or 0
            latest_nav_date = session.query(func.max(ETFNav.record_date)).scalar()
            latest_holding_date = session.query(func.max(ETFHolding.record_date)).scalar()

            return {
                "github": manager.get_metadata(),
                "total_funds": total_funds,
                "funds_with_holdings": funds_with_holdings,
                "funds_with_nav": funds_with_nav,
                "total_holdings_records": total_holdings,
                "total_nav_records": total_navs,
                "latest_nav_date": latest_nav_date.strftime("%Y-%m-%d") if latest_nav_date else None,
                "latest_holding_date": latest_holding_date.strftime("%Y-%m-%d") if latest_holding_date else None,
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def list_etfs(
        query: str = "",
        category: str = "",
        has_holdings_only: bool = False,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """
        List or search ETFs from GitHub data by code/name keyword and/or category, including latest NAV, price, and premium/discount.
        """
        q_kw = _validate_keyword(query, "query", allow_empty=True)
        cat_kw = _validate_keyword(category, "category", allow_empty=True)
        safe_limit = _clamp_int(limit, default=50, min_val=1, max_val=500)

        with manager.get_session() as session:
            q = session.query(ETFFund)
            if q_kw:
                q = q.filter(
                    ETFFund.etf_code.contains(q_kw.upper(), autoescape=True)
                    | ETFFund.name.contains(q_kw, autoescape=True)
                )
            if cat_kw:
                q = q.filter(ETFFund.category.contains(cat_kw, autoescape=True))

            if has_holdings_only:
                holding_subq = session.query(ETFHolding.etf_code).distinct()
                q = q.filter(ETFFund.etf_code.in_(holding_subq))

            total_matched = q.count()
            funds = q.order_by(asc(ETFFund.etf_code)).limit(safe_limit).all()
            fund_codes = [f.etf_code for f in funds]

            holding_codes: set[str] = set()
            nav_map: Dict[str, ETFNav] = {}
            if fund_codes:
                holding_codes = {
                    c[0]
                    for c in session.query(ETFHolding.etf_code)
                    .filter(ETFHolding.etf_code.in_(fund_codes))
                    .distinct()
                    .all()
                }
                subq_nav = (
                    session.query(ETFNav.etf_code, func.max(ETFNav.record_date).label("max_date"))
                    .filter(ETFNav.etf_code.in_(fund_codes))
                    .group_by(ETFNav.etf_code)
                    .subquery()
                )
                latest_navs = (
                    session.query(ETFNav)
                    .join(
                        subq_nav,
                        (ETFNav.etf_code == subq_nav.c.etf_code) & (ETFNav.record_date == subq_nav.c.max_date),
                    )
                    .all()
                )
                nav_map = {n.etf_code: n for n in latest_navs}

            items: List[Dict[str, Any]] = []
            for f in funds:
                nav_item = nav_map.get(f.etf_code)
                items.append({
                    "etf_code": f.etf_code,
                    "name": f.name,
                    "issuer": f.issuer,
                    "category": f.category,
                    "has_holdings": f.etf_code in holding_codes,
                    "nav": nav_item.nav if nav_item else None,
                    "close_price": nav_item.close_price if nav_item else None,
                    "premium_discount_pct": nav_item.premium_discount_pct if nav_item else None,
                    "nav_date": nav_item.record_date.strftime("%Y-%m-%d") if nav_item else None,
                })

            return {
                "github_commit": manager.get_metadata().get("commit_sha"),
                "total_matched": total_matched,
                "returned": len(items),
                "items": items,
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_etf_summary(etf_code: str) -> Dict[str, Any]:
        """
        Get detailed metadata, latest NAV/price/premium-discount, and available holdings dates for a specific ETF code (e.g. '0050', '00401A').
        """
        code = _validate_etf_code(etf_code)
        with manager.get_session() as session:
            fund = session.query(ETFFund).filter_by(etf_code=code).first()
            if not fund:
                raise ToolError(f"ETF not found: {code}")

            repo = ETFRepository(session)
            latest_nav = repo.get_latest_nav(code)
            available_dates = repo.get_available_dates(code)
            latest_holding_date = available_dates[0] if available_dates else None
            latest_holdings_count = 0
            if latest_holding_date:
                latest_holdings_count = (
                    session.query(ETFHolding)
                    .filter(ETFHolding.etf_code == code, ETFHolding.record_date == latest_holding_date)
                    .count()
                )

            return {
                "etf_code": fund.etf_code,
                "name": fund.name,
                "issuer": fund.issuer,
                "category": fund.category,
                "tracking_index": fund.tracking_index,
                "currency": fund.currency,
                "latest_nav": {
                    "nav": latest_nav.nav,
                    "close_price": latest_nav.close_price,
                    "premium_discount_pct": latest_nav.premium_discount_pct,
                    "prev_nav": latest_nav.prev_nav,
                    "record_date": latest_nav.record_date.strftime("%Y-%m-%d"),
                } if latest_nav else None,
                "holdings_summary": {
                    "latest_date": latest_holding_date.strftime("%Y-%m-%d") if latest_holding_date else None,
                    "count": latest_holdings_count,
                    "available_dates": [d.strftime("%Y-%m-%d") for d in available_dates],
                },
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_etf_holdings(
        etf_code: str,
        record_date: str = "",
        top_n: int = 50,
    ) -> Dict[str, Any]:
        """
        Get constituent holdings (stock_code, stock_name, weight, shares) for an ETF on a specific date (YYYY-MM-DD) or latest available date.
        """
        code = _validate_etf_code(etf_code)
        clean_date = (record_date or "").strip()
        target_d = _validate_date(clean_date, "record_date") if clean_date else None
        safe_top = _clamp_int(top_n, default=50, min_val=1, max_val=500)

        with manager.get_session() as session:
            fund = session.query(ETFFund).filter_by(etf_code=code).first()
            if not fund:
                raise ToolError(f"ETF not found: {code}")

            repo = ETFRepository(session)
            all_dates = repo.get_available_dates(code)
            date_strs = [d.strftime("%Y-%m-%d") for d in all_dates]

            if target_d is not None and target_d not in all_dates:
                avail = ", ".join(date_strs[:10]) if date_strs else "none"
                raise ToolError(
                    f"No holdings data for {code} on {target_d.strftime('%Y-%m-%d')}. "
                    f"Available dates: {avail}"
                )

            holdings = repo.get_latest_holdings(code, target_date=target_d)
            actual_date = holdings[0].record_date.strftime("%Y-%m-%d") if holdings else None
            total_weight = sum(h.weight for h in holdings)

            return {
                "etf_code": code,
                "etf_name": fund.name,
                "issuer": fund.issuer,
                "record_date": actual_date,
                "available_dates": date_strs,
                "total_count": len(holdings),
                "returned": min(len(holdings), safe_top),
                "total_weight": round(total_weight, 2),
                "holdings": [
                    {
                        "stock_code": h.stock_code,
                        "stock_name": h.stock_name,
                        "weight": round(h.weight, 4),
                        "shares": h.shares,
                        "market_value": h.market_value,
                    }
                    for h in holdings[:safe_top]
                ],
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_etf_nav_history(etf_code: str, limit: int = 30) -> Dict[str, Any]:
        """
        Get historical daily NAV, close price, and premium/discount percentage for an ETF.
        """
        code = _validate_etf_code(etf_code)
        safe_limit = _clamp_int(limit, default=30, min_val=1, max_val=500)

        with manager.get_session() as session:
            fund = session.query(ETFFund).filter_by(etf_code=code).first()
            if not fund:
                raise ToolError(f"ETF not found: {code}")

            repo = ETFRepository(session)
            navs = repo.get_nav_history(code, limit=safe_limit)
            return {
                "etf_code": code,
                "etf_name": fund.name,
                "count": len(navs),
                "records": [
                    {
                        "record_date": n.record_date.strftime("%Y-%m-%d"),
                        "nav": n.nav,
                        "close_price": n.close_price,
                        "premium_discount_pct": n.premium_discount_pct,
                        "prev_nav": n.prev_nav,
                    }
                    for n in navs
                ],
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def compare_etf_holdings(etf_code: str, date_old: str, date_new: str) -> Dict[str, Any]:
        """
        Compare constituent changes (added, removed, and weight diffs) for an ETF between two dates (YYYY-MM-DD).
        """
        code = _validate_etf_code(etf_code)
        d_old = _validate_date(date_old, "date_old")
        d_new = _validate_date(date_new, "date_new")

        with manager.get_session() as session:
            fund = session.query(ETFFund).filter_by(etf_code=code).first()
            if not fund:
                raise ToolError(f"ETF not found: {code}")

            repo = ETFRepository(session)
            result = repo.compare_etf_dates(code, d_old, d_new)
            return {
                "etf_code": code,
                "date_old": d_old.strftime("%Y-%m-%d"),
                "date_new": d_new.strftime("%Y-%m-%d"),
                **result,
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def search_stock_in_etfs(keyword: str, limit: int = 50) -> Dict[str, Any]:
        """
        Search across all ETFs in GitHub data for a constituent stock by ticker code (e.g. '2330', 'NVDA', 'AAPL') or name (e.g. '台積電').
        """
        kw = _validate_keyword(keyword, "keyword")
        safe_limit = _clamp_int(limit, default=50, min_val=1, max_val=500)

        with manager.get_session() as session:
            repo = ETFRepository(session)
            results = repo.find_stock_across_etfs(kw, limit=safe_limit)
            return {
                "keyword": kw,
                "count": len(results),
                "results": results,
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_stock_weight_history(
        etf_code: str,
        stock_keyword: str,
        limit: int = 180,
    ) -> Dict[str, Any]:
        """
        Track weight and share count history of a specific constituent stock inside an ETF over time.
        """
        code = _validate_etf_code(etf_code)
        kw = _validate_keyword(stock_keyword, "stock_keyword")
        safe_limit = _clamp_int(limit, default=180, min_val=1, max_val=500)

        with manager.get_session() as session:
            fund = session.query(ETFFund).filter_by(etf_code=code).first()
            if not fund:
                raise ToolError(f"ETF not found: {code}")

            repo = ETFRepository(session)
            history = repo.get_stock_history_in_etf(code, kw, limit=safe_limit)
            return {
                "etf_code": code,
                "stock_keyword": kw,
                "count": len(history),
                "history": history,
            }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def query_knowledge_graph(
        etf_code: str = "",
        stock_keyword: str = "",
        category: str = "",
        min_weight: float = 0.0,
        top_etfs: int = 30,
        top_holdings_per_etf: int = 15,
    ) -> Dict[str, Any]:
        """
        Build a bipartite ETF-to-Stock knowledge graph from latest GitHub holdings data.
        - Provide etf_code (e.g. '0050', '00401A') to highlight that ETF and all its constituent stocks.
        - Or provide stock_keyword (e.g. '2330', 'NVDA', '台積電') to highlight matching stock(s) and all ETFs holding them.
        - Omit both for a market-wide interconnected constellation graph of top ETFs and their core holdings.
        """
        clean_etf = _validate_etf_code(etf_code) if (etf_code or "").strip() else None
        clean_stock = _validate_keyword(stock_keyword, "stock_keyword", allow_empty=True) or None
        clean_cat = _validate_keyword(category, "category", allow_empty=True) or None
        raw_min_w = float(min_weight if min_weight is not None else 0.0)
        if not math.isfinite(raw_min_w) or raw_min_w < 0.0 or raw_min_w > 100.0:
            raise ToolError("min_weight must be a finite number between 0 and 100.")
        safe_min_w = raw_min_w
        safe_top_etfs = _clamp_int(top_etfs, default=30, min_val=1, max_val=80)
        safe_top_holdings = _clamp_int(top_holdings_per_etf, default=15, min_val=1, max_val=200)

        with manager.get_session() as session:
            if clean_etf:
                fund = session.query(ETFFund).filter_by(etf_code=clean_etf).first()
                if not fund:
                    raise ToolError(f"ETF not found: {clean_etf}")
            repo = ETFRepository(session)
            graph = repo.build_knowledge_graph(
                etf_code=clean_etf,
                stock_keyword=clean_stock,
                category=clean_cat,
                min_weight=safe_min_w,
                top_etfs=safe_top_etfs,
                top_holdings_per_etf=safe_top_holdings,
            )
            return {
                "github_commit": manager.get_metadata().get("commit_sha"),
                **graph,
            }

    @mcp.resource("etf://stats")
    def resource_market_stats() -> Dict[str, Any]:
        """Market overview statistics from the synced GitHub ETF database."""
        try:
            return get_market_stats()
        except Exception as exc:
            raise ResourceError(str(exc)) from exc

    @mcp.resource("etf://graph")
    def resource_knowledge_graph() -> Dict[str, Any]:
        """Market-wide ETF-to-Stock knowledge graph from latest holdings."""
        try:
            return query_knowledge_graph(top_etfs=25, top_holdings_per_etf=10)
        except Exception as exc:
            raise ResourceError(str(exc)) from exc

    @mcp.resource("etf://etf/{etf_code}/holdings")
    def resource_etf_holdings(etf_code: str) -> Dict[str, Any]:
        """Latest holdings snapshot for the specified ETF code."""
        try:
            return get_etf_holdings(etf_code=etf_code, top_n=100)
        except ToolError as exc:
            raise ResourceError(str(exc)) from exc
        except Exception as exc:
            raise ResourceError(str(exc)) from exc

    return mcp


def run_mcp_server(
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8001,
) -> None:
    if not (1 <= int(port) <= 65535):
        raise ValueError("port must be between 1 and 65535.")
    server = create_mcp_server()
    if transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport=transport, host=host, port=port)


def main() -> None:
    parser = argparse.ArgumentParser(description="Taiwan ETF GitHub MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP host when using HTTP/SSE transport")
    parser.add_argument("--port", type=int, default=8001, help="HTTP port when using HTTP/SSE transport")
    args = parser.parse_args()
    run_mcp_server(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
