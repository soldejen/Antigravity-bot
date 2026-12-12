"""Walk-forward out-of-sample backtesting with qtmath risk metrics."""

from .runner import BacktestResult, run_walk_forward_backtest

__all__ = ["BacktestResult", "run_walk_forward_backtest"]
