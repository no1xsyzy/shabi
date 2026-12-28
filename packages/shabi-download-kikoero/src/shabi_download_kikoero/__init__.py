from typing import Literal

from shabi_core import DownloadActor


class KikoeroDownloader(DownloadActor):
    cls: Literal["shabi_download_kikoero"] = "shabi_download_kikoero"
