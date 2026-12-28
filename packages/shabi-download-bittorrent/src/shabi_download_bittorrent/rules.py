"""PBH-BTN/BTN-Collected-Rules, distributed by the upstream project under CC BY 4.0."""

from ipaddress import ip_network

import libtorrent as lt
from shabi_core import StorageActor

RULES_URL = "https://raw.githubusercontent.com/PBH-BTN/BTN-Collected-Rules/main/combine/all.txt"


def parse_rules(text: str) -> lt.ip_filter:
    rules = lt.ip_filter()
    count = 0
    for line in text.lstrip("\ufeff").splitlines():
        entry = line.partition("#")[0].strip()
        if not entry:
            continue
        net = ip_network(entry, strict=False)
        if not net.prefixlen:
            raise ValueError("Refusing a catch-all PBH-BTN rule")
        # libtorrent's Python binding exposes the blocked flag as the integer 1.
        rules.add_rule(str(net.network_address), str(net.broadcast_address), 1)
        count += 1
    if not count:
        raise ValueError("No PBH-BTN rules found")
    return rules


def update_cache(storage: StorageActor, text: str) -> lt.ip_filter:
    rules = parse_rules(text)
    storage.write_state("bt.rules", text.encode())
    return rules
