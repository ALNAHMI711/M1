from app.testnet_risk import set_risk_limits

WIDE_LIMITS = {
    "capital_limit": "1000", "max_risk_per_trade_pct": "5",
    "max_daily_loss_pct": "5", "max_open_risk_pct": "20",
    "max_asset_exposure_pct": "50", "max_market_exposure_pct": "80",
    "max_open_positions": 10,
}


def configure_risk_limits(**overrides):
    """Explicit limits for isolated test databases; production has no defaults."""
    return set_risk_limits({**WIDE_LIMITS, **overrides}, actor="test-admin")
