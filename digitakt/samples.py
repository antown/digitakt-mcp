"""Map stored sample assignments, without inferring names or actual playback."""


def references(items: list[dict]) -> dict:
    by_number = {}
    for item in items:
        for track, data in item["tracks"].items():
            if "sample" not in data:
                continue
            key = f"{item['pattern']} {track}"
            for step, number in [("default", data["sample"]), *data["sample_locks"].items()]:
                by_number.setdefault(f"{number:03}", {}).setdefault(key, []).append(step)
    return dict(sorted(by_number.items()))
