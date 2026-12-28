from typing import Literal

from shabi_core import ProvideActor


class KikoeroProvider(ProvideActor):
    cls: Literal["shabi_provide_kikoero"] = "shabi_provide_kikoero"
