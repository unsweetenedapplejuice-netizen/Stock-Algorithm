"""Cluster historical market conditions and make Alpaca paper-trading decisions.

Each five-minute bar with enough prior history is an observation. Clusters
are learned from earlier observations and labeled using their average
six-observation-ahead close-price change. Run without --execute to print
decisions only. Orders are paper-only and require the explicit --execute flag.
"""

import argparse
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from scipy.cluster.hierarchy import dendrogram, fcluster, linkage
from sklearn.preprocessing import StandardScaler


ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "Stock_Linear_Regression_Database.db"
SYMBOLS = ("GOOGL", "MSFT", "TSLA")
HORIZON_OBSERVATIONS = 6
BAR_MINUTES = 5
CLUSTER_COUNT = 10
MAX_ORDERS_PER_SYMBOL_PER_DAY = 4
MAX_ORDERS_PER_DAY = MAX_ORDERS_PER_SYMBOL_PER_DAY * len(SYMBOLS)
SIGNAL_THRESHOLDS = {
    "GOOGL": (0.5, 0.0),
    "MSFT": (1.0, 0.0),
    "TSLA": (0.1, -1.0),
}
FEATURES = [
    "recent_return",
    "rolling_volatility",
    "price_range_pct",
    "volume_ratio",
]


def add_market_features(frame):
    """Calculate market-condition features using only current and past bars."""
    frame = frame.sort_values("ts_utc").copy()
    one_bar_return = frame["close"].pct_change(fill_method=None)
    frame["recent_return"] = frame["close"].pct_change(
        periods=3, fill_method=None
    )
    frame["rolling_volatility"] = one_bar_return.rolling(12).std()
    frame["price_range_pct"] = (frame["high"] - frame["low"]) / frame["close"]
    volume_average = frame["volume"].rolling(20).mean()
    frame["volume_ratio"] = frame["volume"] / volume_average
    return frame.replace([float("inf"), float("-inf")], float("nan"))


def load_observations():
    """Load bars read-only and build past-only features plus future labels."""
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"Stock database not found: {DB_PATH}")

    connection = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        bars = pd.read_sql_query(
            """
            SELECT symbol, ts_utc, high, low, close, volume
            FROM stock_bars
            ORDER BY symbol, ts_utc
            """,
            connection,
        )
    finally:
        connection.close()

    if bars.empty:
        raise RuntimeError("The stock_bars table contains no data.")

    bars["ts_utc"] = pd.to_datetime(bars["ts_utc"], utc=True, errors="coerce")
    for column in ("high", "low", "close", "volume"):
        bars[column] = pd.to_numeric(bars[column], errors="coerce")
    bars = bars.dropna(subset=["symbol", "ts_utc", "high", "low", "close", "volume"])

    missing_symbols = sorted(set(SYMBOLS) - set(bars["symbol"].unique()))
    if missing_symbols:
        raise RuntimeError(
            "The database is missing required symbols: " + ", ".join(missing_symbols)
        )
    if bars.duplicated(["symbol", "ts_utc"]).any():
        raise RuntimeError("The database contains duplicate symbol/timestamp bars.")

    observations = []
    for symbol in SYMBOLS:
        frame = bars.loc[bars["symbol"] == symbol].copy()
        frame = add_market_features(frame)
        frame["future_close"] = frame["close"].shift(-HORIZON_OBSERVATIONS)
        frame["future_change"] = frame["future_close"] - frame["close"]
        frame = frame.dropna(subset=FEATURES).copy()
        observations.append(frame)

    return pd.concat(observations, ignore_index=True)


def assign_to_nearest_cluster(features, scaler, centroids, cluster_ids):
    """Assign a new row using the nearest training-cluster centroid."""
    scaled = scaler.transform(features[FEATURES])
    distances = ((scaled[:, None, :] - centroids[None, :, :]) ** 2).sum(axis=2)
    return cluster_ids[distances.argmin(axis=1)]


def save_dendrogram(linkage_matrix, symbol, output_dir):
    """Save a readable truncated dendrogram for the training observations."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    figure, axis = plt.subplots(figsize=(12, 6))
    dendrogram(
        linkage_matrix,
        truncate_mode="lastp",
        p=40,
        show_contracted=True,
        ax=axis,
    )
    axis.set_title(f"{symbol} hierarchical clustering (training data)")
    axis.set_xlabel("Training observations (truncated)")
    axis.set_ylabel("Ward distance")
    figure.tight_layout()
    figure.savefig(output_dir / f"{symbol.lower()}_dendrogram.png", dpi=150)
    plt.close(figure)


def signal_for_average_change(
    average_change,
    buy_threshold,
    sell_threshold,
):
    if average_change > buy_threshold:
        return "BUY"
    if average_change < sell_threshold:
        return "SELL"
    return "HOLD"


def fit_stock_clusters(
    frame,
    symbol,
    cluster_count,
    plot_dir=None,
):
    """Fit clusters on earlier bars and report performance on later bars."""
    buy_threshold, sell_threshold = SIGNAL_THRESHOLDS[symbol]
    stock = frame.loc[frame["symbol"] == symbol].sort_values("ts_utc").copy()
    labeled = stock.dropna(subset=["future_change"]).reset_index(drop=True)
    split_at = int(len(labeled) * 0.8)
    train_end = split_at - HORIZON_OBSERVATIONS
    training = labeled.iloc[:train_end].copy()
    testing = labeled.iloc[split_at:].copy()

    if len(training) < max(30, cluster_count * 5):
        raise RuntimeError(
            f"{symbol} has too few training observations ({len(training)})."
        )
    if testing.empty:
        raise RuntimeError(f"{symbol} has no chronological holdout observations.")

    scaler = StandardScaler()
    scaled_training = scaler.fit_transform(training[FEATURES])
    linkage_matrix = linkage(scaled_training, method="ward")
    training["cluster"] = fcluster(
        linkage_matrix, t=cluster_count, criterion="maxclust"
    )

    cluster_returns = training.groupby("cluster")["future_change"].mean()
    centroids = (
        training.assign(
            **{
                feature: scaled_training[:, index]
                for index, feature in enumerate(FEATURES)
            }
        )
        .groupby("cluster")[FEATURES]
        .mean()
    )
    centroid_cluster_ids = centroids.index.to_numpy(dtype=int)

    def signal_for(cluster_id):
        return signal_for_average_change(
            float(cluster_returns.loc[cluster_id]),
            buy_threshold,
            sell_threshold,
        )

    testing["cluster"] = assign_to_nearest_cluster(
        testing, scaler, centroids.to_numpy(), centroid_cluster_ids
    )
    testing["signal"] = testing["cluster"].map(signal_for)

    print(f"\n{symbol}: {len(training)} training, {len(testing)} holdout observations")
    print("Training-cluster average six-observation price changes:")
    for cluster_id, average_change in cluster_returns.sort_index().items():
        count = int((training["cluster"] == cluster_id).sum())
        print(
            f"  Cluster {cluster_id}: {count} observations, "
            f"mean=${average_change:+.4f} per share -> {signal_for(cluster_id)}"
        )

    holdout_means = testing.groupby("signal")["future_change"].mean()
    if not holdout_means.empty:
        print("Holdout mean future price change by signal:")
        for signal, average_change in holdout_means.items():
            print(f"  {signal}: ${average_change:+.4f} per share")

    if plot_dir is not None:
        save_dendrogram(linkage_matrix, symbol, plot_dir)
        print(f"  Dendrogram saved to {plot_dir / (symbol.lower() + '_dendrogram.png')}")

    return {
        "scaler": scaler,
        "centroids": centroids.to_numpy(),
        "cluster_ids": centroid_cluster_ids,
        "cluster_returns": cluster_returns,
    }


def get_live_features(data_client, symbol):
    """Fetch completed five-minute Alpaca bars and calculate matching features."""
    try:
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    except ImportError as exc:
        raise SystemExit(
            "Missing alpaca-py. Install project dependencies with "
            "'python -m pip install -r requirements.txt'."
        ) from exc

    now = datetime.now(timezone.utc)
    request = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame(BAR_MINUTES, TimeFrameUnit.Minute),
        start=now - timedelta(days=5),
        end=now,
        limit=10000,
        feed="iex",
    )
    bars = data_client.get_stock_bars(request).data.get(symbol, [])
    if not bars:
        return None

    frame = pd.DataFrame(
        {
            "ts_utc": [bar.timestamp for bar in bars],
            "high": [float(bar.high) for bar in bars],
            "low": [float(bar.low) for bar in bars],
            "close": [float(bar.close) for bar in bars],
            "volume": [float(bar.volume) for bar in bars],
        }
    )
    frame["ts_utc"] = pd.to_datetime(frame["ts_utc"], utc=True, errors="coerce")
    frame = frame.dropna(subset=["ts_utc"])
    now_utc = pd.Timestamp.now(tz="UTC")
    completed = frame["ts_utc"] + pd.Timedelta(minutes=BAR_MINUTES) <= now_utc
    frame = frame.loc[completed]
    if frame.empty:
        return None

    frame = add_market_features(frame)
    features = frame.dropna(subset=FEATURES)
    return features.tail(1) if not features.empty else None


def get_cluster_signal(
    model,
    features,
    buy_threshold,
    sell_threshold,
):
    """Return cluster id, historical cluster mean, and its trading signal."""
    cluster_id = int(
        assign_to_nearest_cluster(
            features,
            model["scaler"],
            model["centroids"],
            model["cluster_ids"],
        )[0]
    )
    average_change = float(model["cluster_returns"].loc[cluster_id])
    return (
        cluster_id,
        average_change,
        signal_for_average_change(average_change, buy_threshold, sell_threshold),
    )


def get_credentials():
    """Load Alpaca credentials from the project .env or environment."""
    try:
        from dotenv import load_dotenv
    except ImportError as exc:
        raise SystemExit(
            "Missing python-dotenv. Install project dependencies with "
            "'python -m pip install -r requirements.txt'."
        ) from exc

    load_dotenv(ROOT / ".env")
    key = os.getenv("ALPACA_API_KEY_FOR_HIERARCHICAL_CLUSTERING_MODEL")
    secret = os.getenv("ALPACA_SECRET_KEY_FOR_HIERARCHICAL_CLUSTERING_MODEL")
    if not key or not secret:
        raise RuntimeError(
            "Set ALPACA_API_KEY_FOR_HIERARCHICAL_CLUSTERING_MODEL and "
            "ALPACA_SECRET_KEY_FOR_HIERARCHICAL_CLUSTERING_MODEL in .env "
            "or the environment."
        )
    return key, secret


def make_bar_order_id(symbol, bar_timestamp):
    timestamp = pd.Timestamp(bar_timestamp)
    if timestamp.tzinfo is None:
        raise ValueError("Bar timestamp must include a timezone.")
    timestamp = timestamp.tz_convert("UTC")
    return f"hc-{symbol}-{timestamp.strftime('%Y%m%dT%H%M%S')}"


def submit_paper_orders(trading_client, decisions, order_notional):
    """Submit paper orders within daily and per-bar limits."""
    try:
        from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
        from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest
    except ImportError as exc:
        raise SystemExit(
            "Missing alpaca-py. Install project dependencies with "
            "'python -m pip install -r requirements.txt'."
        ) from exc

    clock = trading_client.get_clock()
    if not clock.is_open:
        print(f"Market is closed; no orders submitted. Next open: {clock.next_open}")
        return

    if not decisions:
        print("No stock decisions are available; no orders submitted.")
        return

    now_ny = datetime.now(ZoneInfo("America/New_York"))
    start_of_day = now_ny.replace(hour=0, minute=0, second=0, microsecond=0)
    today_orders = trading_client.get_orders(
        filter=GetOrdersRequest(
            status=QueryOrderStatus.ALL,
            after=start_of_day.astimezone(timezone.utc),
            until=now_ny.astimezone(timezone.utc),
            limit=500,
            symbols=list(SYMBOLS),
        )
    )
    if not isinstance(today_orders, list):
        raise RuntimeError("Alpaca returned an unexpected order-list response.")
    if len(today_orders) >= 500:
        raise RuntimeError(
            "At least 500 orders were returned for today; refusing to trade "
            "because the daily limits cannot be verified safely."
        )

    daily_order_counts = {
        symbol: sum(order.symbol == symbol for order in today_orders)
        for symbol in SYMBOLS
    }
    seen_bar_order_ids = {
        symbol: {
            order.client_order_id
            for order in today_orders
            if order.symbol == symbol and order.client_order_id
        }
        for symbol in SYMBOLS
    }
    total_orders_today = sum(daily_order_counts.values())

    positions = {
        position.symbol: position
        for position in trading_client.get_all_positions()
    }
    for symbol, decision in decisions.items():
        if decision["signal"] not in ("BUY", "SELL"):
            continue

        client_order_id = make_bar_order_id(symbol, decision["timestamp"])
        if client_order_id in seen_bar_order_ids[symbol]:
            print(
                f"{symbol}: skipped; an order was already submitted for "
                f"bar {decision['timestamp']}."
            )
            continue
        if daily_order_counts[symbol] >= MAX_ORDERS_PER_SYMBOL_PER_DAY:
            print(
                f"{symbol}: skipped; daily limit of "
                f"{MAX_ORDERS_PER_SYMBOL_PER_DAY} orders reached."
            )
            continue
        if total_orders_today >= MAX_ORDERS_PER_DAY:
            print(f"Daily limit of {MAX_ORDERS_PER_DAY} total orders reached.")
            break

        position = positions.get(symbol)
        if decision["signal"] == "BUY":
            if position is not None:
                print(f"{symbol}: paper BUY skipped; a position already exists.")
                continue
            request = MarketOrderRequest(
                symbol=symbol,
                notional=order_notional,
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY,
                client_order_id=client_order_id,
            )
            trading_client.submit_order(order_data=request)
            print(f"{symbol}: PAPER BUY submitted (notional=${order_notional:.2f}).")
        elif decision["signal"] == "SELL":
            if position is None:
                print(f"{symbol}: paper SELL skipped; no position to close.")
                continue
            quantity = float(position.qty)
            if quantity <= 0:
                print(f"{symbol}: paper SELL skipped; position is not long.")
                continue
            request = MarketOrderRequest(
                symbol=symbol,
                qty=quantity,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
                client_order_id=client_order_id,
            )
            trading_client.submit_order(order_data=request)
            print(f"{symbol}: PAPER SELL submitted (qty={quantity:g}).")
        else:
            continue

        daily_order_counts[symbol] += 1
        total_orders_today += 1
        seen_bar_order_ids[symbol].add(client_order_id)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--clusters",
        type=int,
        default=CLUSTER_COUNT,
        help=f"Maximum requested clusters per stock (default: {CLUSTER_COUNT}).",
    )
    parser.add_argument(
        "--save-dendrograms",
        action="store_true",
        help="Save a truncated dendrogram PNG for each stock.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Submit orders to the Alpaca PAPER account. Default: decisions only.",
    )
    parser.add_argument(
        "--order-notional",
        type=float,
        default=10.0,
        help="Dollar value per paper buy order (default: $10).",
    )
    args = parser.parse_args()
    if args.clusters < 2:
        parser.error("--clusters must be at least 2.")
    if args.order_notional <= 0:
        parser.error("--order-notional must be greater than zero.")
    return args


def main():
    args = parse_args()
    frame = load_observations()
    models = {}
    plot_dir = None
    if args.save_dendrograms:
        plot_dir = ROOT / "Explore_Stocks_Files" / "dendrograms"
        plot_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"Signals use mean future close-price change over the next "
        f"{HORIZON_OBSERVATIONS} stored observations."
    )
    print("Per-stock signal thresholds (dollars per share):")
    for symbol in SYMBOLS:
        buy_threshold, sell_threshold = SIGNAL_THRESHOLDS[symbol]
        print(
            f"  {symbol}: BUY if > ${buy_threshold:.2f}; "
            f"SELL if < ${sell_threshold:.2f}; otherwise HOLD."
        )
    print(
        "Clustering is trained on the first 80% of labeled observations; "
        "the final six training observations are purged before the holdout."
    )
    print(
        f"Order limits: {MAX_ORDERS_PER_SYMBOL_PER_DAY} orders per stock per "
        f"New York trading day; {MAX_ORDERS_PER_DAY} total for this algorithm."
    )

    for symbol in SYMBOLS:
        models[symbol] = fit_stock_clusters(
            frame,
            symbol,
            args.clusters,
            plot_dir,
        )

    key, secret = get_credentials()
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient
    except ImportError as exc:
        raise SystemExit(
            "Missing alpaca-py. Install project dependencies with "
            "'python -m pip install -r requirements.txt'."
        ) from exc

    data_client = StockHistoricalDataClient(key, secret)
    trading_client = TradingClient(key, secret, paper=True) if args.execute else None
    decisions = {}
    for symbol in SYMBOLS:
        live_features = get_live_features(data_client, symbol)
        if live_features is None:
            print(f"{symbol}: skipped; no complete live feature row available.")
            continue

        cluster_id, average_change, signal = get_cluster_signal(
            models[symbol],
            live_features,
            *SIGNAL_THRESHOLDS[symbol],
        )
        live_price = float(live_features["close"].iloc[0])
        timestamp = live_features["ts_utc"].iloc[0]
        decisions[symbol] = {
            "signal": signal,
            "cluster_id": cluster_id,
            "average_change": average_change,
            "live_price": live_price,
            "timestamp": timestamp,
        }
        print(
            f"{symbol}: latest completed bar {timestamp}, "
            f"close=${live_price:.2f}, cluster={cluster_id}, "
            f"historical cluster mean=${average_change:+.4f} per share "
            f"-> {signal}"
        )

    if args.execute:
        submit_paper_orders(trading_client, decisions, args.order_notional)
    else:
        print("Decision-only mode; pass --execute to submit PAPER orders.")

    print(
        "Cluster thresholds apply to per-share price change, not total "
        "position profit/loss."
    )


if __name__ == "__main__":
    main()