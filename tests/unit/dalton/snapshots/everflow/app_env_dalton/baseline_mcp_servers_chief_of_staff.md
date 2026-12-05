<mcp-servers>
Each server below is importable as `tools.<server_name>` inside `execute_code`; read the tool's doc under `.agents/tools/docs/<server_name>/` before you call it the first time.


x_api: Search X (Twitter) posts and fetch users, tweets, and reply threads. Read-only.
  Instructions: Use for X/Twitter search and thread retrieval. Tools: search_posts, search_all_posts, get_conversation, get_user_by_username, get_tweet_by_id. For a single known X post URL, prefer web_fetch; reserve these tools for search, aggregation, and thread traversal. Every call needs bearer_token from the vault: `from vault import get; token = get("X_BEARER_TOKEN")`. Prefer search_posts by default; reach for search_all_posts only when the user needs posts older than ~7 days. See skills/x-api/ for usage and errors.
  - Tools: 5 tools available

scrape: Web scraping with anti-bot bypass and markdown extraction
  Instructions: Use scrape_page for one URL, scrape_pages for batches. Start with mode='fast'; use 'browser' for JS-rendered pages, 'stealth' for bot-protected sites (add solve_cloudflare=true if still blocked). extraction: markdown|html|text.
  - Tools: 2 tools available

researchdata: Legacy routed research gateway (use a route's dedicated dalton_* connector when mounted; use this gateway only for routes still served here); call via execute_code.
  Instructions: 兼容型研究数据路由网关，仅在 execute_code（代码执行）中通过 tools.researchdata 调用。本轮已挂载对应的独立连接器（dalton_*）时直接调用该连接器；其余仍由本网关提供的路由再通过本网关调用。来源分工：事实查公告（filings），解读查研报与纪要，管理层原话查业绩会转写（transcript）。各工具的路由清单、操作与参数细节（含美国证监会 SEC 表单顶层参数、分页与缓存字段）以 catalog()、catalog(route=...) 或 .agents/tools/docs/researchdata/ 为准。调用要点：省略 timeout（超时时间，由网关按路由设定）；只读取检索返回的原样 doc_id（文档编号），长正文用 params.offset 与 params.max_chars 分页；单家公司检索将中英文公司名与股票代码合写一次查完，先设 limit（条数上限）20 以内，查 transcript 将 start/end（起止日期）收窄到业绩会前后几天。结果契约：ok: false 表示调用失败（含参数错误），按 hint（处理建议）修正参数、重试、换源或写明取数失败；真实无匹配返回 ok: true 加 empty_reason（空结果原因）；status: empty 表示本轮未检索到。引用时依据 _sources（来源元数据）注明出处、发布方与日期；专家访谈与管理层会议均已合规放行，可正常用于研究与引用。
  Available tools:
    - catalog(category: string = None) -> Any: 研究数据目录、来源口径、实际执行与交接路径。分类可省略。
    - finance(route: string, mode: string = fetch, operation: string = None, ticker: string = None, query: string = None, series: string = None, concept: string = None, item: string = None, document: string = None, form: string = None, dataset: string = None, start: string = None, end: string = None, as_of: string = None, vintage: string = None, limit: integer = 3, timeout: integer = 180, params: object = None) -> Any: 财务与行情。fetch 实际执行已接通路由；handoff_required 表示仍须当前 agent 按返回说明调用原工具，尚未取数。先 catalog 查看路由和口径。
    - macro(route: string, mode: string = fetch, operation: string = None, ticker: string = None, query: string = None, series: string = None, concept: string = None, item: string = None, document: string = None, form: string = None, dataset: string = None, start: string = None, end: string = None, as_of: string = None, vintage: string = None, limit: integer = 3, timeout: integer = 180, params: object = None) -> Any: 宏观与流动性。fetch 实际执行已接通路由；handoff_required 表示仍须当前 agent 按返回说明调用原工具，尚未取数。先 catalog 查看路由和口径。
    - news(route: string, mode: string = fetch, operation: string = None, ticker: string = None, query: string = None, series: string = None, concept: string = None, item: string = None, document: string = None, form: string = None, dataset: string = None, start: string = None, end: string = None, as_of: string = None, vintage: string = None, limit: integer = 3, timeout: integer = 180, params: object = None) -> Any: 新闻与公告。fetch 实际执行已接通路由；handoff_required 表示仍须当前 agent 按返回说明调用原工具，尚未取数。先 catalog 查看路由和口径。
    - research(route: string, mode: string = fetch, operation: string = None, ticker: string = None, query: string = None, series: string = None, concept: string = None, item: string = None, document: string = None, form: string = None, dataset: string = None, start: string = None, end: string = None, as_of: string = None, vintage: string = None, limit: integer = 3, timeout: integer = 180, params: object = None) -> Any: 研报、访谈与内部资料。fetch 实际执行已接通路由；handoff_required 表示仍须当前 agent 按返回说明调用原工具，尚未取数。先 catalog 查看路由和口径。
    - community(route: string, mode: string = fetch, operation: string = None, ticker: string = None, query: string = None, series: string = None, concept: string = None, item: string = None, document: string = None, form: string = None, dataset: string = None, start: string = None, end: string = None, as_of: string = None, vintage: string = None, limit: integer = 3, timeout: integer = 180, params: object = None) -> Any: 社区与另类数据。fetch 实际执行已接通路由；handoff_required 表示仍须当前 agent 按返回说明调用原工具，尚未取数。先 catalog 查看路由和口径。

dalton_sec: SEC EDGAR XBRL facts with deterministic period normalization (calendar/fiscal quarter, annual, YTD, derived Q4, trailing) and restatement selection.
  Instructions: Use `get_company_facts(ticker, concepts, period)` for exact quarterly/annual/YTD/derived Q4/trailing SEC XBRL numbers with explicit `restatement` (`as_reported` vs `latest`) and `accession_no` provenance. Use `list_filings(ticker)` to list recent 10-K/10-Q/20-F/6-K filings.
  - Tools: 2 tools available

price_data: OHLCV price data and short sale analytics for stocks, commodities, crypto, forex
  Instructions: Use for raw OHLCV time series data (get_stock_data/get_asset_data) and short interest/volume data (get_short_data). Supports daily and intraday intervals. Short data supports date range filters.
  Available tools:
    - get_stock_data(symbol: string, interval: string = 1day, start_date: string = None, end_date: string = None, extended_hours: boolean = False) -> dict: Fetch OHLCV price bars for a stock.

Intervals: 1min|5min|15min|30min|1hour|4hour|1day. Intraday needs start_date
and end_date.

Args:
    symbol: Ticker — US "AAPL", HK "0700.HK", A-share "600519.SH", LSE "VOD.L", futures "NQ=F", index "^TNX".
    interval: See above.
    start_date: "YYYY-MM-DD[ HH:MM]".
    end_date: Same format.
    extended_hours: Include pre/post-market intraday bars (default False).

Returns:
    dict: {symbol, interval, currency?, timezone, count, data, source,
    price_treatment, name?, in_progress?, truncated?, incomplete?}. data:
    list of {date, open, high, low, close, volume} ascending (oldest first);
    date exchange-local "YYYY-MM-DD[ HH:MM:SS]"; prices in `currency` major
    units. price_treatment: raw|split_adjusted|dividend_adjusted.
    in_progress: date of a forming last bar; some daily feeds omit it.
    truncated: true if a size cap cut the oldest bars. incomplete: true if
    bars in the window are missing. On error: {error: <code>, detail}.

    - get_asset_data(symbol: string, asset_type: string, interval: string = 1day, from_date: string = None, to_date: string = None, extended_hours: boolean = False) -> dict: Fetch OHLCV bars for a stock, commodity, crypto, or forex pair.

Intervals: 1min|5min|1hour|1day; intraday needs dates.

Args:
    symbol: Commodity "GCUSD"/"CL=F", crypto "BTCUSD", forex "EURUSD".
    asset_type: stock|commodity|crypto|forex.
    interval: See above.
    from_date: "YYYY-MM-DD[ HH:MM]".
    to_date: Same format.
    extended_hours: Include pre/post-market intraday bars (default False).

Returns:
    dict: {symbol, asset_type, interval, currency?, timezone, count, data,
    source, price_treatment, name?, in_progress?, truncated?, incomplete?}.
    data: list of {date, open, high, low, close, volume} ascending; date
    exchange-local "YYYY-MM-DD[ HH:MM:SS]"; prices in `currency` major
    units. price_treatment: raw|split_adjusted|dividend_adjusted.
    in_progress: date of a forming last bar. truncated: true if a size cap
    cut the oldest bars. incomplete: true if bars in the window are missing.
    On error: {error: <code>, detail}.

    - get_short_data(symbol: string, data_type: string = both, from_date: string = None, to_date: string = None, limit: integer = 20) -> dict: Fetch short interest and/or short volume for a US stock.

Short interest is FINRA bi-monthly (settlement_date); short volume is daily
off-exchange (date).

Args:
    symbol: Stock ticker, e.g. "AAPL".
    data_type: "short_interest", "short_volume", or "both" (default).
    from_date: "YYYY-MM-DD" start filter (optional).
    to_date: "YYYY-MM-DD" end filter (optional).
    limit: Max records per section (default 20, max 50000).

Returns:
    dict: {symbol, timezone, count, data, source, data_type}. data is a dict
    of {short_interest, short_volume} lists (requested sections only), newest
    first. Record fields are vendor-native (e.g. settlement_date);
    short_volume_ratio is a percent (43.3 = 43.3%). Partial failures appear
    in an `errors` map. On error: {error: <code>, detail}.


fundamentals: Raw fundamental data, analyst estimates and ratings, ownership, and technical indicators for multi-year analysis
  Instructions: Use for financial statements, ratios, growth metrics, valuation data, analyst estimates, ratings and price targets, earnings surprises, insider trades, dividends/splits, shares float, key executives, and technical indicators. Returns raw JSON for programmatic analysis, charting, and model building.
  - Tools: 15 tools available

macro: Economic indicators, treasury rates, earnings calendar, and macro events
  Instructions: Use for macro-economic data: GDP, CPI, unemployment, treasury yield curve, risk-free rate for DCF, earnings calendar by date range, and economic event calendar. Returns raw JSON.
  - Tools: 5 tools available

options: Options contracts chain, historical OHLCV, and delayed snapshots
  Instructions: Use for in-depth options analysis: list contracts/chain (get_options_chain), historical OHLCV bars (get_options_prices), and snapshots with session prices, greeks, IV and open interest (get_options_snapshot). Returns raw JSON for programmatic analysis, charting, and strategy modeling. Options tickers use format O:AAPL251219C00150000.
  - Tools: 3 tools available

yf_price: Yahoo Finance price history, dividends, and splits data
  Instructions: Use for historical OHLCV price data, dividend history, stock splits, and multi-stock price comparisons. Returns large time series ideal for code-based analysis.
  - Tools: 4 tools available

yf_market: Yahoo Finance market status, search, screener, calendars, sectors
  Instructions: Use for ticker search, stock screening (custom and predefined), earnings calendars, market status, and sector/industry analysis. Best for market-wide discovery and screening.
  - Tools: 7 tools available

yf_fundamentals: Yahoo Finance financial statements, earnings, company info, and valuations
  Instructions: Use for income statements, balance sheets, cash flow, earnings data, company info, and valuation comparisons across multiple stocks. Returns structured financial data ideal for fundamental analysis.
  - Tools: 9 tools available

yf_analysis: Yahoo Finance analyst data, holdings, insiders, news, and ESG
  Instructions: Use for analyst recommendations, price targets, upgrades/downgrades, earnings estimates, institutional/mutual fund holders, insider transactions, news, and ESG sustainability scores.
  - Tools: 14 tools available
</mcp-servers>