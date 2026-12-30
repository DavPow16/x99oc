"""Which changes need the user's confirmation. No Qt here, so it is easy to test."""


def reasons(system: dict, args: dict) -> list[str]:
    found = []
    ratios = args.get("ratios")
    if ratios:
        stock = system["stock_ratios"]
        per_core = ratios * len(stock) if len(ratios) == 1 else ratios
        above = [(n, r) for n, (r, s) in enumerate(zip(per_core, stock, strict=True), 1) if r > s]
        if above:
            text = ", ".join(f"{r}x with {n} active" for n, r in above)
            found.append(f"Above the stock maximum: {text}.")
    for domain in ("core", "cache"):
        wanted = args.get(domain)
        if not wanted:
            continue
        now = system["mailbox"][domain] or {"override": False, "volts": 0, "offset_mv": 0}
        raised = (
            wanted.get("offset_mv", now["offset_mv"]) > now["offset_mv"]
            or wanted.get("volts", now["volts"]) > now["volts"]
            or (wanted.get("override", now["override"]) and not now["override"])
        )
        if raised:
            found.append(f"This raises the {domain} voltage.")
    return found
