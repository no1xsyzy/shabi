from typing import Literal

from shabi_core import ScrapeActor


class DlsiteScraper(ScrapeActor):
    cls: Literal["shabi_scrape_dlsite"] = "shabi_scrape_dlsite"
