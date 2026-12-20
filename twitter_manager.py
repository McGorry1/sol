"""twitter_manager.py — minimal stub. No posting yet."""
class TwitterManager:
    def __init__(self, settings):
        self.last_marketcap_milestone = 0
    def post_token_launch(self) -> bool:
        return False

    def post_price_update(self, price: float, change: float) -> bool:
        return False

    def post_milestone(self, kind: str, value: float) -> bool:
        return False